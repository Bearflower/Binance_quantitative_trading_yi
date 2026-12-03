import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from shared.binance_api import BinanceClient,BinanceAPIError
from strategies.grid.execution.request_budget import GridBinanceClient,RequestBudget


def test_soft_ip_headroom_keeps_safety_lane_and_hard_backoff_blocks_it():
    b=RequestBudget(clock=lambda:10)
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'2144','Date':'Thu, 03 Dec 2026 05:05:58 GMT'})
    assert not b.has_capacity(40,priority='normal')
    assert b.has_capacity(40,priority='safety')
    assert b.has_capacity(100,priority='protection')
    b.observe(429,{'Retry-After':'120'})
    assert not b.has_capacity(1,priority='protection')
    assert b.hard_cooldown_until==130


def test_local_reserve_and_projected_hard_ip_usage_are_not_bypassed():
    b=RequestBudget(clock=lambda:10);b.used.append((10,1050))
    assert not b.has_capacity(1,priority='normal')
    assert b.has_capacity(40,priority='safety')
    assert b.has_capacity(100,priority='protection')
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'2390'})
    assert not b.has_capacity(40,priority='protection')
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'bad'})
    assert b.last_ip_weight==2390


@pytest.mark.asyncio
async def test_soft_throttle_is_not_reported_as_exchange_failure(monkeypatch):
    from strategies.grid.execution.request_budget import request_priority
    transport=AsyncMock(return_value={'ok':True})
    monkeypatch.setattr(BinanceClient,'_request_once',transport)
    c=GridBinanceClient('test','test',use_unified_account=False)
    c.request_budget.observe(200,{'X-MBX-USED-WEIGHT-1M':'2144'})
    try:
        with request_priority('safety'):
            assert await c._request('GET','/fapi/v1/openOrders')=={'ok':True}
        transport.assert_awaited_once()
    finally:await c.close()


@pytest.mark.asyncio
async def test_internal_deferral_never_enters_http_retry_or_fakes_429(monkeypatch,caplog):
    from strategies.grid.execution.read_recovery import QuotaDeferred
    transport=AsyncMock(return_value={});monkeypatch.setattr(BinanceClient,'_request_once',transport)
    c=GridBinanceClient('test','test',use_unified_account=False)
    c.request_budget.observe(200,{'X-MBX-USED-WEIGHT-1M':'2144'})
    try:
        with pytest.raises(QuotaDeferred) as error:await c._request('GET','/fapi/v1/openOrders')
        assert error.value.http_status is None and error.value.status_code is None
        transport.assert_not_awaited()
        assert '429' not in str(error.value) and 'HTTP' not in caplog.text
    finally:await c.close()

from tests.test_grid_execution.test_protected_reads import protected,make_service
from decimal import Decimal as D


def test_owned_flat_grid_can_queue_internally_without_a_hard_lock(protected):
    from strategies.grid.execution.quota_wait import QuotaWait
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected
    store.conn.execute('DELETE FROM fill');store.conn.execute('DELETE FROM protection');store.conn.execute('DELETE FROM order_intent')
    store.prepare_order(1,0,'ENTRY','BUY',D(1600),D('.06'),'eg-new')
    store.record_order('eg-new','22','NEW',D(0));r.record_verified(None,now)
    q=QuotaWait(engine)
    assert q.defer(QuotaDeferred('soft_headroom'),now_ms=now,visible=True)
    assert store.engine_state()['state']=='ACTIVE' and q.active()
    assert q.defer(QuotaDeferred('local_headroom'),now_ms=now+60000,visible=True)
    assert q.active()['deadline_ms']==now+180000
    assert not q.confirm(now_ms=now+60001)
    r.record_verified(None,now+65002)
    assert q.confirm(now_ms=now+65002) and not q.active()


def test_internal_wait_requires_actual_native_protection_when_position_exists(protected):
    from strategies.grid.execution.quota_wait import QuotaWait
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected
    q=QuotaWait(engine)
    assert q.defer(QuotaDeferred('headroom'),now_ms=now,visible=True)
    store.conn.execute("UPDATE protection SET status='UNKNOWN'")
    assert not q.defer(QuotaDeferred('headroom'),now_ms=now+1,visible=True)
    assert store.engine_state()['state']=='LOCKED'


def test_quota_wait_deadline_survives_recreation_and_does_not_clear_operator_lock(protected):
    from strategies.grid.execution.quota_wait import QuotaWait
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected
    q=QuotaWait(engine);assert q.defer(QuotaDeferred('headroom'),now_ms=now,visible=True)
    assert QuotaWait(engine).expire(now+180000)
    assert store.engine_state()['state']=='LOCKED'
    assert not QuotaWait(engine).confirm(now_ms=now+180001)

@pytest.mark.asyncio
async def test_first_fill_has_confirmed_native_stop_before_audit_is_deferred(protected):
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected;s,ex=make_service(protected)
    store.conn.execute('DELETE FROM fill');store.conn.execute('DELETE FROM protection')
    store.conn.execute("UPDATE order_intent SET status='NEW',executed_qty='0'")
    r.record_verified(None,now)
    ex.open_stops.return_value=[]
    ex.open_orders.side_effect=QuotaDeferred('safety_audit_reserved')
    ex.place_stop=AsyncMock(return_value={'algoId':3})
    ex.query_stop=AsyncMock(side_effect=lambda cid:dict(stop,clientAlgoId=cid))
    s._signal_stale=lambda _:False
    event={'e':'ORDER_TRADE_UPDATE','o':dict(s='ETHUSDT',c='eg-entry',i=1,S='BUY',x='TRADE',X='FILLED',l='.064',z='.064',L='1691.92',t=102)}
    r.collect_event(event)
    assert await s._on_event(event) is False
    assert len(store.all_fills())==1 and store.engine_state()['state']=='ACTIVE'
    assert engine.quota_wait.active() and store.active_protections()[0]['status']=='NEW'
    ex.place_stop.assert_awaited_once();ex.close_position.assert_not_awaited()

@pytest.mark.asyncio
async def test_ip_capacity_reserves_concurrent_requests_and_never_regresses_headers():
    b=RequestBudget(clock=lambda:10)
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'2350','Date':'Thu, 03 Dec 2026 05:05:50 GMT'})
    first=await b.acquire(40,priority='protection',wait=False,track_ip=True)
    from strategies.grid.execution.read_recovery import QuotaDeferred
    with pytest.raises(QuotaDeferred):await b.acquire(40,priority='protection',wait=False,track_ip=True)
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'2390','Date':'Thu, 03 Dec 2026 05:05:51 GMT'},ticket=first)
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'2355','Date':'Thu, 03 Dec 2026 05:05:50 GMT'})
    assert b.ip_usage()==2390 and not b.has_capacity(40,priority='protection')

@pytest.mark.asyncio
async def test_true_read_hold_cannot_extend_earlier_quota_deadline(protected,monkeypatch):
    from strategies.grid.execution.read_recovery import QuotaDeferred,ExchangeReadUnavailable
    store,engine,r,now,stop=protected;s,ex=make_service(protected)
    assert engine.quota_wait.defer(QuotaDeferred('headroom'),now_ms=now,visible=True)
    r.record_verified(stop,now+170000)
    from strategies.grid.execution.risk import beijing_day
    store.record_equity_checkpoint(beijing_day(now+170000),D(300),D(300),D(300),now+170000,verified=True,transfer_fingerprint='none')
    assert r.defer(ExchangeReadUnavailable('timeout'),now_ms=now+170000)
    engine.exit_all=AsyncMock(return_value=True)
    monkeypatch.setattr('strategies.grid.execution.main.time.time',lambda:(now+180000)/1000)
    await s.tick()
    assert store.engine_state()['lock_reason']=='internal quota wait exceeded recovery window'
    engine.exit_all.assert_awaited_once_with(1,trigger='quota_wait_deadline')

@pytest.mark.asyncio
async def test_quota_recovery_checks_hard_grid_boundary_before_reconcile(protected):
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected;s,ex=make_service(protected)
    assert engine.quota_wait.defer(QuotaDeferred('headroom'),now_ms=now,visible=True)
    s.trailing=SimpleNamespace(guard=AsyncMock(return_value=False))
    engine.reconcile=AsyncMock(return_value=True)
    await s.tick()
    s.trailing.guard.assert_awaited_once_with(1)
    engine.reconcile.assert_not_awaited()
    assert engine.quota_wait.active()


def test_settled_flat_recovery_retires_expired_quota_fence(protected):
    from strategies.grid.execution.read_recovery import QuotaDeferred
    store,engine,r,now,stop=protected
    assert engine.quota_wait.defer(QuotaDeferred('headroom'),now_ms=now,visible=True)
    assert engine.quota_wait.expire(now+180000)
    locked=store.engine_state()
    store.prepare_order(1,0,'EXIT','SELL',D(1690),D('.064'),'eg-exit-proof')
    store.record_order('eg-exit-proof','2','FILLED',D('.064'))
    store.record_fill('eg-exit-proof','2','102',D('.064'),D(1690))
    store.conn.execute("UPDATE protection SET status='CANCELED'")
    store.close_epoch(1)
    assert store.finish_position_recovery(locked['updated_at_ms'],1,2,now+180001,
        reason='internal quota wait exceeded recovery window',journal_digest=store.recovery_journal_digest())
    assert store.engine_state()['state']=='FLAT' and not engine.quota_wait.active()
    assert not engine.quota_wait.expire(now+180002)
    assert r.get('grid_quota_retired:'+str(now))['reason']=='verified_flat_recovery'
