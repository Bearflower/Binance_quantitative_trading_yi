from decimal import Decimal as D
import importlib.util
import pytest


def test_policy_module_exists():
    assert importlib.util.find_spec('shared.entry_risk_policy') is not None


def test_pressure_sizing_floor_and_immutable_input():
    from shared.entry_risk_policy import size_reduced_entry
    signal = dict(quantity=D('10.03'), entry_price=D('100.034'), leverage=5,
                  initial_stop_loss=D('95'), direction='LONG')
    filters = dict(stepSize='0.1', tickSize='0.05', minQty='0.1', minNotional='5')
    sized = size_reduced_entry(signal, filters, D('.5'), D('.002'), [D('.3'), D('.3')])
    assert sized.quantity == D('5.0')
    assert sized.price == D('100.05')
    assert sized.risk <= sized.original_risk * D('.5')
    assert signal['quantity'] == D('10.03')
    assert size_reduced_entry(signal, filters, D('.5'), D('.002'), [D('.3'), D('.3')]) == sized


@pytest.mark.parametrize('field,value', [('quantity','NaN'), ('leverage','0'), ('initial_stop_loss','105')])
def test_invalid_signal_rejected(field,value):
    from shared.entry_risk_policy import size_reduced_entry, EntryDenied
    signal = dict(quantity='10', entry_price='100', leverage=5, initial_stop_loss='95', direction='LONG')
    signal[field] = value
    with pytest.raises(EntryDenied):
        size_reduced_entry(signal, dict(stepSize='.1',tickSize='.01',minQty='.1',minNotional='5'), D('.5'), D('.002'),[D('.3'),D('.3')])


def test_minimum_lot_exception_never_exceeds_original_signal():
    from shared.entry_risk_policy import size_reduced_entry, EntryDenied
    filters = dict(stepSize='1', tickSize='.01', minQty='1', minNotional='5')
    signal = dict(quantity='1', entry_price='100', leverage=5,
                  initial_stop_loss='95', direction='LONG')
    sized = size_reduced_entry(signal, filters, D('.5'), D('.002'), [D('.3'), D('.3')])
    assert sized.quantity == sized.original_quantity == D(1)
    assert sized.margin == D(20)
    assert sized.exit_ratios == (D(1), D(0))
    assert sized.risk == sized.original_risk
    with pytest.raises(EntryDenied):
        size_reduced_entry(dict(signal, quantity='0.8'), filters, D('.5'),
                           D('.002'), [D('.3'), D('.3')])


def test_bnb_reduced_two_lots_keeps_single_tp_and_remainder():
    from shared.entry_risk_policy import size_reduced_entry
    signal = dict(quantity='0.04',entry_price='688.68',leverage=5,
                  initial_stop_loss='675',direction='LONG',tp1_price='710',tp2_price='730')
    filters = dict(stepSize='0.01',tickSize='0.01',minQty='0.01',minNotional='5')
    sized = size_reduced_entry(signal,filters,D('0.5'),D('0.002'),
                               [D('0.3'),D('0.3')],tp_offset=D('0.0015'))
    assert sized.quantity == D('0.02')
    assert sized.exit_ratios == (D('0.5'),D('0'))
    assert sized.quantity * sized.exit_ratios[0] == D('0.01')
    assert sized.quantity * (1-sum(sized.exit_ratios)) == D('0.01')
    assert sized.risk <= sized.original_risk * D('0.5')


@pytest.mark.parametrize('original,min_qty,first',[
    ('0.06','0.01','0.01'),('0.14','0.03','0.03')])
def test_recurring_single_tp_ratio_reconstructs_exact_exchange_lot(original,min_qty,first):
    from shared.entry_risk_policy import size_reduced_entry
    signal=dict(quantity=original,entry_price='700',leverage=5,
                initial_stop_loss='680',direction='LONG',tp1_price='720',tp2_price='740')
    filters=dict(stepSize='0.01',tickSize='0.01',minQty=min_qty,minNotional='5')
    sized=size_reduced_entry(signal,filters,D('.5'),D('.002'),[D('.3'),D('.3')],tp_offset=D('.0015'))
    actual=(sized.quantity*sized.exit_ratios[0]//D('.01'))*D('.01')
    assert actual == D(first)


@pytest.mark.asyncio
async def test_bnb_single_tp_protection_uses_actual_risk_plan():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.protection_retry import fill_entry_protection_orders,build_position_state,protection_complete
    from strategies.btc_eth_aggressive.strategy import PositionState
    strategy=SimpleNamespace(
        _get_grade_risk=lambda grade: {'partial_take_profit': {'tp1_close_ratio':D('.3'),'tp2_close_ratio':D('.3')}},
        risk_config={},_get_precision_params=AsyncMock(return_value=(D('.01'),D('.01'))),
        _apply_limit_offset=lambda price, offset, direction: price,
        _adjust_quantity_precision=lambda quantity,step: quantity//step*step,
        _place_conditional_order_and_record=AsyncMock(return_value=11),
        _place_tp_order=AsyncMock(return_value=12),strategy_name='btc_eth_aggressive')
    signal=dict(direction='LONG',grade='B',initial_stop_loss='675',tp1_price='710',tp2_price='730',
                entry_price='688.68',atr='10',timestamp='2026-11-09T11:10:00',
                _risk_exit_ratios=['0.5','0'])
    ids=await fill_entry_protection_orders(strategy,'BNBUSDT',signal,D('.02'))
    assert ids == {'stop':11,'tp1':12,'tp2':None}
    assert strategy._place_tp_order.await_count == 1
    assert strategy._place_tp_order.await_args.args[4] == D('.01')
    position=build_position_state(PositionState,signal,SimpleNamespace(order_id=99,avg_price=D('688.68')),D('.02'))
    position.stop_loss_order_id=ids['stop'];position.tp1_order_id=ids['tp1']
    assert position.exit_ratios == (D('.5'),D('0'))
    assert protection_complete(position)


@pytest.mark.asyncio
async def test_full_tp_single_lot_keeps_position_and_hard_stop():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.protection_retry import _establish_position
    position = SimpleNamespace(protection_pending=False)
    strategy = SimpleNamespace(
        _resolve_entry_quantity=AsyncMock(return_value=D('.01')),
        _get_precision_params=AsyncMock(return_value=(D('.01'), D('.01'))),
        _build_position_state=lambda signal, entry, qty: position,
        _place_entry_protection_orders=AsyncMock(return_value={'stop': 1, 'tp1': 2, 'tp2': None}),
        _apply_protection_order_ids=lambda pos, ids: None,
        positions={},
    )
    signal = {'_risk_exit_ratios': ['1', '0']}
    result = await _establish_position(strategy, 'BTCUSDT', signal, SimpleNamespace())
    assert result is position
    assert strategy.positions['BTCUSDT'] is position
    strategy._place_entry_protection_orders.assert_awaited_once()


@pytest.mark.asyncio
async def test_single_lot_partial_fill_is_flattened_before_position_registration(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.protection_retry import _establish_position
    from shared.reduce_only_close import CloseOutcome, CLOSE_FILLED
    close = AsyncMock(return_value=CloseOutcome(status=CLOSE_FILLED,
        closed_qty=D('.01'),target_qty=D('.01'),success=True))
    monkeypatch.setattr('shared.reduce_only_close.close_remaining',close)
    strategy=SimpleNamespace(
        _resolve_entry_quantity=AsyncMock(return_value=D('.01')),
        _get_precision_params=AsyncMock(return_value=(D('.01'),D('.01'))),
        _release_claim_if_no_position=AsyncMock(),
        binance=SimpleNamespace(get_position=AsyncMock(return_value=[]),
            get_um_account_positions=AsyncMock(return_value=[]),
            get_open_orders=AsyncMock(return_value=[]),
            get_open_algo_orders=AsyncMock(return_value=[])),positions={})
    signal={'_risk_exit_ratios':['.5','0']}
    result=await _establish_position(strategy,'BNBUSDT',signal,SimpleNamespace())
    assert result is None and strategy.positions == {}
    close.assert_awaited_once()
    strategy._release_claim_if_no_position.assert_awaited_once()


@pytest.mark.asyncio
async def test_single_lot_partial_fill_keeps_position_if_account_inventory_disagrees(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.protection_retry import _establish_position
    from shared.reduce_only_close import CloseOutcome, CLOSE_FILLED
    monkeypatch.setattr('shared.reduce_only_close.close_remaining',AsyncMock(
        return_value=CloseOutcome(status=CLOSE_FILLED,closed_qty=D('.01'),
                                  target_qty=D('.01'),success=True)))
    strategy=SimpleNamespace(
        _resolve_entry_quantity=AsyncMock(return_value=D('.01')),
        _get_precision_params=AsyncMock(return_value=(D('.01'),D('.01'))),
        _release_claim_if_no_position=AsyncMock(),
        binance=SimpleNamespace(get_position=AsyncMock(return_value=[]),
            get_um_account_positions=AsyncMock(return_value=[{'symbol':'BNBUSDT','positionAmt':'0.01'}]),
            get_open_orders=AsyncMock(return_value=[]),get_open_algo_orders=AsyncMock(return_value=[])),
        _build_position_state=lambda signal,entry,qty: SimpleNamespace(protection_pending=False),
        _place_entry_protection_orders=AsyncMock(return_value={'stop':1,'tp1':None,'tp2':None}),
        _apply_protection_order_ids=lambda position,ids: None,
        positions={})
    result=await _establish_position(strategy,'BNBUSDT',{'_risk_exit_ratios':['.5','0']},SimpleNamespace())
    assert result is strategy.positions['BNBUSDT']
    strategy._release_claim_if_no_position.assert_not_awaited()

@pytest.mark.asyncio
async def test_hrs_all_entry_modes_and_direct_add_deny_without_database():
    from strategies.hrs.strategy import HRSStrategy
    obj=object.__new__(HRSStrategy)
    for mode in ('standard','lv_rm'):
        assert await obj.execute_signal({'entry_mode':mode}) is False
    assert await obj._handle_add_position('AAA','SHORT',10,100,[]) is False


@pytest.mark.asyncio
async def test_aggressive_direct_entry_and_add_deny_before_any_exchange_writer():
    from strategies.btc_eth_aggressive.strategy import BTCEthStrategy
    obj=object.__new__(BTCEthStrategy)
    assert await obj.execute_signal({}) is False
    assert await obj._place_entry_order('AAA',{}) is None
    assert await obj._add_position('AAA',None,{}) is False


@pytest.mark.asyncio
async def test_shared_final_gate_cannot_be_bypassed():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.protection_retry import place_and_wait_entry_order
    strategy=SimpleNamespace(my_record_name='btc_eth_aggressive',binance=AsyncMock())
    assert await place_and_wait_entry_order(strategy,'AAA',{}) is None
    strategy.binance.place_order.assert_not_called()


def test_short_actual_tp_limit_notional_is_checked():
    from shared.entry_risk_policy import size_reduced_entry, EntryDenied
    with pytest.raises(EntryDenied):
        size_reduced_entry(dict(quantity='10',entry_price='100',leverage=5,initial_stop_loss='105',direction='SHORT',tp1_price='.8',tp2_price='2'),dict(stepSize='.1',tickSize='.01',minQty='.1',minNotional='5'),D('.5'),D('.002'),[D('.3'),D('.3')],tp_offset=D('.0015'))


@pytest.mark.parametrize('quantity,entry,step,min_notional,stop,tp1',[
    ('0.002','74500','0.001','50','73000','76000'),
    ('0.030','2120','0.001','20','2070','2180'),
])
def test_aggressive_btc_eth_small_lot_uses_full_tp1(quantity,entry,step,min_notional,stop,tp1):
    from shared.entry_risk_policy import size_reduced_entry
    sized=size_reduced_entry(dict(quantity=quantity,entry_price=entry,leverage=5,
                                  initial_stop_loss=stop,direction='LONG',
                                  tp1_price=tp1,tp2_price=str(D(tp1)*D('1.02'))),
                            dict(stepSize=step,tickSize='.01',minQty=step,
                                 minNotional=min_notional),D('.5'),D('.002'),
                            [D('.3'),D('.3')],tp_offset=D('.0015'))
    assert sized.exit_ratios == (D(1),D(0))
    assert sized.risk <= sized.original_risk * D('.5')


@pytest.mark.parametrize('quantity,entry,step,min_notional,stop,tp1', [
    ('0.001', '74500', '0.001', '50', '73000', '76000'),
    ('0.010', '2120', '0.001', '20', '2070', '2180'),
])
def test_aggressive_one_exchange_lot_keeps_exact_original_size(quantity,entry,step,min_notional,stop,tp1):
    from shared.entry_risk_policy import size_reduced_entry
    sized = size_reduced_entry(
        dict(quantity=quantity, entry_price=entry, leverage=5,
             initial_stop_loss=stop, direction='LONG', tp1_price=tp1,
             tp2_price=str(D(tp1)*D('1.02'))),
        dict(stepSize=step, tickSize='.01', minQty=step, minNotional=min_notional),
        D('.5'), D('.002'), [D('.3'), D('.3')], tp_offset=D('.0015'))
    assert sized.quantity == D(quantity)
    assert sized.exit_ratios == (D(1), D(0))
    assert sized.risk == sized.original_risk

@pytest.mark.asyncio
async def test_hrs_executor_direct_writers_deny():
    from strategies.hrs.executor import TradingExecutor
    from unittest.mock import AsyncMock
    obj=object.__new__(TradingExecutor)
    obj.binance_client=AsyncMock()
    obj._get_symbol_precision=AsyncMock(side_effect=RuntimeError("must not reach entry preparation"))
    for method in (obj.execute_short,obj.execute_long):
        for mode in ('standard','lv_rm'):
            result=await method('AAA',100,2,D(1),80,entry_mode=mode)
            assert not result.order_filled
    assert await obj.add_to_position('AAA','short',100,2,D(1),80) is None
    obj._get_symbol_precision.assert_not_called()
    obj.binance_client.set_leverage.assert_not_called()
    obj.binance_client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_confirmed_partial_fill_survives_cancel_failure():
    from shared.order_fill_waiter import wait_order_final_state
    from unittest.mock import AsyncMock
    client=AsyncMock()
    client.get_order.return_value={'status':'PARTIALLY_FILLED','executedQty':'2','origQty':'5','avgPrice':'100','orderId':123}
    client.cancel_order.side_effect=TimeoutError('cancel result unknown')
    result=await wait_order_final_state(client,'AAA',order_id=123,timeout_seconds=.001,check_interval=.002,visibility_delay=0,preserve_confirmed=True)
    assert result.executed_qty==D(2)
    assert result.remaining_qty==D(3)
    assert result.status=='UNKNOWN'

@pytest.mark.asyncio
async def test_empty_position_monitor_always_reconciles_reservations():
    from strategies.btc_eth_aggressive.strategy import BTCEthStrategy
    from unittest.mock import AsyncMock,patch
    obj=object.__new__(BTCEthStrategy)
    obj.positions={}
    obj._cycle_count=0
    obj._unverified_entry_time_symbols=set()
    obj._untracked_stop_retry_symbols=set()
    for method in ('_enforce_allocation_holdings','_check_legacy_untracked_time_stop','_retry_pending_cancellations','_cleanup_residual_orders','_retry_rebuild_pending','_retry_protection_pending','_maybe_cleanup_expired_claims'):
        setattr(obj,method,AsyncMock())
    with patch('strategies.btc_eth_aggressive.strategy.recover_reserved_protection',new_callable=AsyncMock) as recovery:
        await obj.update_positions()
        recovery.assert_awaited_once_with(obj)

@pytest.mark.asyncio
async def test_submission_confirmed_fill_survives_first_read_failure():
    from shared.order_fill_waiter import wait_order_final_state
    from unittest.mock import AsyncMock
    client=AsyncMock()
    client.get_order.side_effect=TimeoutError('query unavailable')
    result=await wait_order_final_state(client,'AAA',order_id=123,timeout_seconds=.001,visibility_delay=0,preserve_confirmed=True,
        initial_order={'status':'PARTIALLY_FILLED','executedQty':'2','origQty':'5','avgPrice':'100','orderId':123})
    assert result.executed_qty==D(2)


@pytest.mark.asyncio
@pytest.mark.parametrize('sid', ['btc_eth','new_coin','btc_eth_aggressive'])
async def test_four_denies_missing_main_risk_point(monkeypatch, sid):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared.entry_risk_policy import RiskPolicyStore, EntryDenied
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    conn=SimpleNamespace(fetchrow=AsyncMock(side_effect=[{'revision':6},None]))
    with pytest.raises(EntryDenied):
        await RiskPolicyStore(SimpleNamespace(pool=True),'default').policy(sid,conn)


@pytest.mark.asyncio
@pytest.mark.parametrize('sid',['btc_eth','new_coin'])
async def test_four_capped_submit_checks_revision_at_transport(monkeypatch,sid):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from shared import classic_entry_guard as guard
    from shared.entry_risk_policy import RiskPolicyStore,EntryDenied
    from shared.order_submission_authorization import authorize_submission
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    mgr=SimpleNamespace(strategy_id=sid,db=SimpleNamespace(pool=True))
    policy=AsyncMock(return_value=dict(mode='capped',revision=7))
    monkeypatch.setattr(RiskPolicyStore,'policy',policy)
    sent=[]
    async def send(**params):
        await authorize_submission('POST','/fapi/v1/order',dict(params,type='LIMIT',price='10'))
        sent.append(params)
    guard.remember(mgr,6,D('11'),D('10'))
    guard.bind_intent(mgr,'AAA','SELL',1,10)
    with pytest.raises(EntryDenied,match='changed'):
        await guard.capped_order(mgr,sid,send,symbol='AAA',side='SELL',quantity='1',order_type='LIMIT')
    assert not sent
    with pytest.raises(EntryDenied,match='missing'):
        await guard.capped_order(mgr,sid,send,symbol='AAA',side='SELL',quantity='1',order_type='LIMIT')
    guard.remember(mgr,7,D('11'),D('10'))
    guard.bind_intent(mgr,'AAA','SELL',1,10)
    await guard.capped_order(mgr,sid,send,symbol='AAA',side='SELL',quantity='1',order_type='LIMIT')
    assert len(sent)==1
    await authorize_submission('POST','/fapi/v1/order',{'reduceOnly':True})
    assert policy.await_count==2


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[{'symbol':'BBB'},{'side':'BUY'},{'quantity':'1.01'},{'price':'10.01'}])
async def test_wire_must_still_fit_verified_order(monkeypatch,change):
    from types import SimpleNamespace
    from shared import classic_entry_guard as guard
    from shared.entry_risk_policy import EntryDenied
    from shared.order_submission_authorization import authorize_submission
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    mgr=SimpleNamespace(strategy_id='new_coin')
    guard.remember(mgr,1,D('10'),D('10'))
    guard.bind_intent(mgr,'AAA','SELL',1,10)
    async def send(**params):
        params.update(change)
        await authorize_submission('POST','/fapi/v1/order',dict(params,type='LIMIT'))
        pytest.fail('order should be blocked')
    with pytest.raises(EntryDenied,match='capped_wire_exceeds_check'):
        await guard.capped_order(mgr,'new_coin',send,symbol='AAA',side='SELL',quantity='1',
                                 order_type='LIMIT',price='10')
