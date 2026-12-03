import time
from decimal import Decimal as D
from unittest.mock import AsyncMock
import pytest
from shared.binance_api import BinanceClient
from strategies.grid.execution.request_budget import GridBinanceClient,request_weight
from strategies.grid.execution.exchange import ClassicGridExchange
from strategies.grid.execution.main import ExecutorService
from strategies.grid.execution.contracts import ExecutionSettings
from strategies.grid.execution.store import DecisionStore,migrate
from tests.test_grid_execution.test_signal_execution_receipt import decision

@pytest.mark.asyncio
@pytest.mark.parametrize('initial_used',[0,195,240,380])
@pytest.mark.parametrize('grid_count',[4,10,12])
async def test_real_client_budget_survives_start_and_first_maintenance(tmp_path,monkeypatch,initial_used,grid_count,preflight_drop=False,soft_window=False):
    orders={}
    async def transport(self,method,path,params=None,signed=True):
        if path.endswith('/dual'):return {'dualSidePosition':False}
        if path.endswith('/symbolConfig'):return [dict(symbol='ETHUSDT',marginType='crossed',leverage=5)]
        if path.endswith('/accountConfig'):return dict(canTrade=True,multiAssetsMargin=False,dualSidePosition=False)
        if path.endswith('/account'):return dict(totalMarginBalance='286',availableBalance='286')
        if path.endswith('/income'):return []
        if path.endswith('/balance'):return [dict(asset='USDT',accountAlias='test')]
        if path.endswith('/positionRisk'):return []
        if path.endswith('/openOrders'):
            if preflight_drop and not orders:
                service.stream.ready=False;service.stream.collecting=False
            return [r for r in orders.values() if r['status']=='NEW']
        if path.endswith('/openAlgoOrders'):return []
        if path.endswith('/price') or path.endswith('/premiumIndex'):return dict(symbol='ETHUSDT',price='1699.70',markPrice='1699.70')
        if path.endswith('/exchangeInfo'):
            return {'symbols':[dict(symbol='ETHUSDT',status='TRADING',filters=[
                dict(filterType='PRICE_FILTER',tickSize='.01'),dict(filterType='LOT_SIZE',stepSize='.001',minQty='.001'),
                dict(filterType='MIN_NOTIONAL',notional='20')])]}
        if path.endswith('/order') and method=='DELETE':
            r=orders[params['origClientOrderId']];r['status']='CANCELED';return r
        if path.endswith('/order') and method=='GET':return orders[params['origClientOrderId']]
        if path.endswith('/order') and method=='POST':
            cid=params['newClientOrderId'];row=dict(symbol='ETHUSDT',clientOrderId=cid,orderId=len(orders)+1,
                side=params['side'],price=params['price'],origQty=params['quantity'],executedQty='0',status='NEW')
            orders[cid]=row;return row
        raise AssertionError((method,path))

    monkeypatch.setattr(BinanceClient,'_request_once',transport)
    client=GridBinanceClient('test','test',use_unified_account=False)
    client.request_budget.used.append((client.request_budget.clock(),initial_used))
    ex=ClassicGridExchange(client)
    path=tmp_path/'livebatch';migrate(path);store=DecisionStore(path);store.bind_account('classic:test')
    settings=ExecutionSettings(mode='live',max_margin_usdt=D(240),max_notional_usdt=D(2400),max_open_orders=13,expected_leverage=5,max_daily_loss_usdt=D(15),max_drawdown_usdt=D(30))
    service=ExecutorService(settings,store,ex,{'GRID_TRAILING_ENABLED':'true','GRID_EXECUTION_HEARTBEAT':str(tmp_path/'heart')})
    service.stream.ready=True;service.stream.collecting=True
    from strategies.grid.execution.risk import RiskAssessment,RiskStatus
    service._risk=AsyncMock(return_value=RiskAssessment(RiskStatus.ALLOW,()))
    d=decision();now=int(time.time()*1000);d.update(calculated_at_ms=now,margin_used='240',sizing_version=2,execution_constraints={'min_grid_count':4},last_closed_kline_ms={tf:now-60000 for tf in ('15m','1h','4h')});d.pop('decision_id');d['grid_params'].update(grid_count=grid_count,grid_spacing=str((D(d['grid_params']['upper_boundary'])-D(d['grid_params']['lower_boundary']))/grid_count),profit_rate='.001');store.publish(d,'batch')
    try:
        await service.tick()
        if preflight_drop:
            assert not orders and store.active_epoch_id() is None
            assert store.engine_state()['state']=='FLAT'
            return
        if store.engine_state()['state']=='FLAT':
            assert not orders and store.next_decision() is not None
            # Expiry of the old window permits a deferred plan, not a new signal.
            client.request_budget.used.clear()
            await service.tick()
        if soft_window:
            budget=client.request_budget
            budget.used.clear();budget.used.append((budget.clock(),928))
            budget.observe(200,{'X-MBX-USED-WEIGHT-1M':'2144'})
            # This is the exact successful-response soft threshold, not HTTP429.
            await service.tick()
            assert store.engine_state()['state']=='ACTIVE',dict(store.engine_state())
            assert len(store.active_orders())==11
            assert not service.read_recovery.active()
            assert not store.conn.execute("SELECT 1 FROM order_intent WHERE role='EXIT'").fetchone()
            assert all(row['status']=='NEW' for row in orders.values())
            return
        assert client.request_budget.has_capacity(160), 'start consumed first-maintenance headroom'
        await service.tick()
        await service.tick()
        assert store.engine_state()['state'] in ('FLAT','ACTIVE'),dict(store.engine_state())
        if store.engine_state()['state']=='FLAT':
            assert not orders and store.next_decision() is not None
        else:
            assert len(store.active_orders())==grid_count+1 and not service.read_recovery.active()
        assert client.request_budget.has_capacity(200)
        assert store.engine_state()['state']=='ACTIVE'
        assert not store.conn.execute("SELECT 1 FROM order_intent WHERE role='EXIT'").fetchone()
    finally:await client.close();store.close()


@pytest.mark.asyncio
async def test_connection_loss_during_initial_audit_cannot_choose_legacy_path(tmp_path,monkeypatch):
    await test_real_client_budget_survives_start_and_first_maintenance(tmp_path,monkeypatch,195,10,preflight_drop=True)


@pytest.mark.asyncio
async def test_1305_soft_ip_observation_cannot_liquidate_owned_flat_grid(tmp_path,monkeypatch):
    await test_real_client_budget_survives_start_and_first_maintenance(tmp_path,monkeypatch,195,10,soft_window=True)
