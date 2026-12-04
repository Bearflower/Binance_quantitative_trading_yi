from unittest.mock import AsyncMock
import pytest
from tests.test_grid_execution.test_steady_account_polling import steady,warm
from tests.test_grid_execution.test_trailing_execution import moving

@pytest.mark.asyncio
async def test_stable_pending_pairs_do_not_force_repeated_full_audits(steady,monkeypatch):
 s,ex,store,epoch,clock,counts=steady;await warm(steady)
 monkeypatch.setattr(s.engine,'pending_obligations',lambda *args:['pending-pair'])
 clock.now=5
 assert await s._enforce_active_limits(epoch)
 assert counts['open_orders']==counts['open_stops']==0

@pytest.mark.asyncio
async def test_pair_recovery_precedes_edge_moves_and_entry_restoration(steady,monkeypatch):
 s,ex,store,epoch,clock,counts=steady;calls=[]
 monkeypatch.setattr(s.engine,'pending_obligations',lambda *args:['pending-pair'])
 s.engine.recover_obligations=AsyncMock(side_effect=lambda *a,**kw:calls.append('pair'))
 s._manage_trailing=AsyncMock(side_effect=lambda *a,**kw:calls.append('move'))
 await s._maintain_active_grid(epoch)
 assert calls==['pair']

@pytest.mark.asyncio
async def test_pair_batch_is_admitted_before_consuming_read_budget(steady,monkeypatch):
 from strategies.grid.execution.request_budget import GridBinanceClient
 s,ex,store,epoch,clock,counts=steady
 client=GridBinanceClient('test','test',use_unified_account=False);ex.client=client
 client.request_budget.used.append((client.request_budget.clock(),800))
 monkeypatch.setattr(s.engine,'pending_obligations',lambda *args:['eg-old-0'])
 s.engine.reconcile=AsyncMock(return_value=True);s.engine._replenish=AsyncMock(return_value=True)
 try:
  await s.engine.recover_obligations(epoch,s.filters)
  s.engine.reconcile.assert_not_awaited();s.engine._replenish.assert_not_awaited()
 finally:await client.close()

@pytest.mark.asyncio
async def test_weighted_restore_keeps_stop_and_makes_pair_progress(steady,monkeypatch):
 import time
 from decimal import Decimal as D
 from strategies.grid.execution.request_budget import GridBinanceClient,RequestBudget,_PRIORITY
 from strategies.grid.execution.fills import ProtectionCoordinator
 from strategies.grid.execution.risk import RiskAssessment,RiskStatus
 s,ex,store,epoch,clock,counts=steady
 store.conn.execute("INSERT INTO schema_meta VALUES('account_identity','classic:test')")
 # A filled sell at the old upper edge, and a lower unfilled buy to restore.
 store.conn.execute("UPDATE order_intent SET level_index=4,side='SELL',price='140',status='FILLED',executed_qty='.1' WHERE client_order_id='eg-old-1'")
 ex.orders['eg-old-1'].update(side='SELL',price='140',status='FILLED',executedQty='.1')
 store.record_fill('eg-old-1','2','50',D('.1'),D(140));ex.quantity=D('-.1');ex.mark=D(135)
 await ProtectionCoordinator(store,ex).ensure(epoch,ex.quantity,D(50),D(190))
 s._risk=AsyncMock(return_value=RiskAssessment(RiskStatus.ALLOW,()))
 await s._on_disconnect()
 assert not await ex.open_orders() and await ex.open_stops()
 assert await s.stream_recovery.resume(epoch,s.filters)
 client=GridBinanceClient('test','test',use_unified_account=False)
 client.request_budget=RequestBudget(clock=lambda:clock.now);ex.client=client
 client.request_budget.used.append((0,780))
 wall=time.time();monkeypatch.setattr(time,'time',lambda:wall+clock.now)
 weights={'position':5,'mark_price':1,'account_info':10,'income':30,'open_orders':40,'open_stops':40,
          'query_stop':5,'query_order':1,'cancel_order':1,'place_limit':1,'place_stop':1,'cancel_stop':1,'verify_account':51}
 for name,weight in weights.items():
  original=getattr(ex,name)
  async def charged(*args,_original=original,_weight=weight,**kwargs):
   await client.request_budget.acquire(_weight,priority=_PRIORITY.get(),wait=False)
   return await _original(*args,**kwargs)
  monkeypatch.setattr(ex,name,charged)
 counts.clear();first_pair=None
 try:
  for tick in range(19):
   clock.now=tick*5
   await s.tick()
   pairs=[o for o in store.active_orders() if o['role']=='REVERSE']
   if pairs:
    first_pair=clock.now
    assert pairs[0]['side']=='BUY' and D(pairs[0]['price'])==130
    break
  assert first_pair is not None and first_pair<=90
  restored_entry=None
  for offset in range(5,125,5):
   clock.now=first_pair+offset
   await s.tick()
   entries=[o for o in store.active_orders() if o['role']=='ENTRY']
   if entries:
    restored_entry=entries[0];break
  assert restored_entry is not None and D(restored_entry['price'])==100
  assert ex.quantity==D('-.1')
  assert store.active_epoch_id()==epoch and store.engine_state()['state']=='ACTIVE'
  assert counts['open_orders']<=16
  assert store.active_protections()[0]['status']=='NEW'
  assert not any(o['role']=='EXIT' for o in store.all_orders())
  ex.close_position.assert_not_awaited()
 finally:await client.close()
