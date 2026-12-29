"""只使用临时共享卷，校验跨服务额度及保护豁免。"""
import asyncio
import sqlite3
from unittest.mock import AsyncMock, MagicMock
import pytest
from shared import egress_budget as quota
from shared.binance_api import BinanceClient
from ai_tuner.engine.request_budget import BudgetedBinanceClient, BudgetYieldError
from strategies.grid.execution.request_budget import GridBinanceClient, QuotaDeferred


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = tmp_path/'共享?.db'
    monkeypatch.setattr(quota, '_clock_id', lambda: 'linux')
    quota.initialize(path, limit=100, reserve=20)
    monkeypatch.setenv('BINANCE_EGRESS_BUDGET_DB',str(path))
    return path


@pytest.mark.asyncio
async def test_shared_weight_reserve_and_rollover(db,monkeypatch):
    now = [1000.2]
    monkeypatch.setattr(quota,'_now',lambda:now[0])
    await quota.admit(80)
    with pytest.raises(quota.Deferred):
        await quota.admit(1)
    await quota.admit(20, priority=True)
    with pytest.raises(quota.Deferred):
        await quota.admit(1, priority=True)
    now[0]+=59.9
    with pytest.raises(quota.Deferred):
        await quota.admit(1)
    now[0]+=1.1
    await quota.admit(80)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad',['missing','locked','clock','corrupt'])
async def test_no_silent_fallback_or_false_exchange_ban(db,bad,monkeypatch):
    conn = sqlite3.connect(db)
    try:
        if bad=='locked':
            conn.execute('BEGIN IMMEDIATE')
        elif bad=='clock':
            monkeypatch.setattr(quota,'_clock_id',lambda:'other')
        elif bad=='corrupt':
            db.write_bytes(b'no')
        else:
            db.unlink()
        with pytest.raises(quota.Deferred):
            await quota.admit(1)
    finally:
        conn.close()


def fake(client):
    client._init_session = AsyncMock()
    client.session = MagicMock()
    resp = client.session.request.return_value.__aenter__.return_value
    resp.status = 200
    resp.headers = {}
    resp.json = AsyncMock(return_value={'orderId': 1})
    return client


@pytest.mark.asyncio
async def test_market_ai_grid_and_shared_clients_share_state(db):
    from services.aggtrade_collector.rest_client import AggTradesRESTClient
    client = fake(BinanceClient('k','s'))
    grid = fake(GridBinanceClient('k','s'))
    ai = fake(BudgetedBinanceClient('k','s'))
    await quota.admit(100, priority=True)
    with pytest.raises(quota.Deferred):
        await client._request_once('GET','/fapi/v1/income')
    with pytest.raises(QuotaDeferred):
        await grid._request_once('GET','/fapi/v1/income')
    with pytest.raises(BudgetYieldError):
        await ai._request_once('GET','/fapi/v1/income')
    assert grid.request_budget.hard_cooldown_until <= grid.request_budget.clock()
    for c in [grid,client,ai]:
        c.session.request.assert_not_called()
    assert await client._request_once('GET','/fapi/v1/order',{'origClientOrderId':'a'})
    assert await client._request_once('POST','/fapi/v1/order',{'reduceOnly':True})
    assert await client._request_once('DELETE','/fapi/v1/order')
    market = object.__new__(AggTradesRESTClient)
    market._session = MagicMock()
    with pytest.raises(quota.Deferred):
        await market._get_once('https://example.invalid/aggTrades',{})
    market._session.get.assert_not_called()


@pytest.mark.asyncio
async def test_reported_weight_and_ban_survive_new_client(db):
    quota.observe(429, {'Retry-After':'120'})
    await quota.drain()
    quota.observe(200, {'X-MBX-USED-WEIGHT-1M':'1'})
    await quota.drain()
    with pytest.raises(quota.Deferred):
        await quota.admit(1, priority=True)


@pytest.mark.asyncio
async def test_exchange_weight_charges_shared_pool(db):
    quota.observe(200, {'X-MBX-USED-WEIGHT-1M':'80'})
    await quota.drain()
    with pytest.raises(quota.Deferred):
        await quota.admit(1)
    await quota.admit(1, priority=True)


@pytest.mark.asyncio
async def test_response_header_followed_by_body_cannot_lose_ban(db):
    for n in range(20):
        quota.observe(200, {'X-MBX-USED-WEIGHT-1M':str(n+1)})
    quota.observe(200, {}, limited=True)
    await quota.drain()
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT blocked FROM policy').fetchone()[0] > quota._now()
        assert conn.execute('SELECT max(reported) FROM usage').fetchone()[0] == 20


@pytest.mark.asyncio
async def test_low_header_does_not_reject_sequential_sampling(db):
    quota.observe(200,{'X-MBX-USED-WEIGHT-1M':'1'})
    await quota.admit(1, priority=True)
    await quota.drain()


@pytest.mark.asyncio
async def test_close_market_prerequisites_stay_available(db):
    await quota.admit(100,priority=True)
    client = fake(BinanceClient('a','b'))
    response = client.session.request.return_value.__aenter__.return_value
    response.json = AsyncMock(return_value={'lastPrice':'1','bids':[], 'asks':[]})
    assert (await client.get_ticker('ETHUSDT'))['lastPrice']=='1'
    assert (await client.get_orderbook('ETHUSDT'))['bids']==[]


@pytest.mark.asyncio
async def test_native_sample_and_short_lived_identity_share_reserved_lane(db,monkeypatch):
    from types import SimpleNamespace
    from shared.readonly_client import ReadOnlyBinanceClient
    from ai_tuner.monitor import evidence_jobs as jobs
    from shared.accounting import classic_attribution
    await quota.admit(80)
    monkeypatch.setattr(jobs,'read_history_acceptance',AsyncMock(return_value=SimpleNamespace(receipt_sha256='proof')))
    async def identity():
        spot = fake(ReadOnlyBinanceClient('a','b',instance_id='account-identity'))
        await spot._request_once('GET','/api/v3/account')
    async def attribute(*args,**kwargs):
        await identity()
        pytest.fail('后台归因不应消费预留')
    async def collect(*args,**kwargs):
        assert kwargs['attribution']['stage']=='request_budget'
        await identity()
        return {'native':True}
    monkeypatch.setattr(classic_attribution,'reconcile_classic_attribution',attribute)
    monkeypatch.setattr(jobs,'collect_classic_risk',collect)
    result = await jobs.EvidenceJobs._capture_classic_risk(SimpleNamespace(db=None,pm=None,_native_priority=None),{'account_id':'a'})
    assert result['native']
    with pytest.raises(quota.Deferred):
        await identity()


@pytest.mark.asyncio
async def test_response_ban_visible_while_flush_is_still_in_flight(db,monkeypatch):
    from threading import Event
    reserved, writing, go, commit = Event(),Event(),Event(),Event()
    update = quota._update
    def blocked(path,cost,priority,*args):
        if cost:
            update(path,cost,priority,*args)
            reserved.set()
            go.wait(2)
        else:
            writing.set()
            commit.wait(2)
            update(path,cost,priority,*args)
    monkeypatch.setattr(quota,'_update',blocked)
    attempt = asyncio.create_task(quota.admit(1))
    try:
        assert await asyncio.to_thread(reserved.wait,1)
        quota.observe(429,{})
        assert await asyncio.to_thread(writing.wait,1)
        go.set()
        with pytest.raises(quota.Deferred):
            await attempt
    finally:
        go.set()
        commit.set()
        await quota.drain()


@pytest.mark.asyncio
async def test_background_identity_cannot_claim_trade_lookup_exception(db):
    from shared.readonly_client import ReadOnlyBinanceClient
    await quota.admit(100,priority=True)
    for client in (fake(ReadOnlyBinanceClient('a','b')),fake(BudgetedBinanceClient('a','b'))):
        with pytest.raises((quota.Deferred,BudgetYieldError)):
            await client._request_once('GET','/fapi/v1/userTrades',{'orderId':1})
