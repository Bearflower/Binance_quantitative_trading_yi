from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from strategies.hrs.equity_evidence import canonical
from strategies.hrs.drawdown_budget import build_drawdown_budget
try:
    from strategies.hrs.drawdown_entry_budget import available_drawdown_budget
except ImportError:
    available_drawdown_budget = None

T = datetime(2026,12,2,3,21,47,tzinfo=timezone.utc)


def parent():
    budget=build_drawdown_budget(equity=D('94.1'),units=D(100),rolling_peak_nav=D(1),
        day_origin_nav=D('.95'),as_of=T,segment_id='segment',daily_segment_id='segment',
        rolling_segment_id='segment',account_id='account',ledger_version=1)
    return dict(account_id='account',segment_id='segment',as_of=T,available_at=T,
        result=dict(ledger_version=1,ready=True,allowed=True),drawdown_budget=budget.to_dict(),
        capture=dict(local={},marks={},settled_reservations={}))


def available(payload,pending=()):
    assert callable(available_drawdown_budget), '缺少剩余回撤门禁'
    return available_drawdown_budget(payload,pending,account='account',digest=canonical(payload)[1],
        fee_rate=D('.0005'),pressure_slippage=D('.02'))


def test_remaining_budget_subtracts_durable_unfilled_reservations():
    payload=parent()
    result=available(payload,[dict(client_order_id='one',symbol='XUSDT',quantity='1',pressure_risk='.08')])
    assert D(result['risk_limit']) == D(result['gross_room'])-D('.08')
    assert 0 <= D('.1')-D(result['gross_room']) <= D('1e-18')


def test_unknown_partial_fill_keeps_full_reservation():
    payload=parent()
    payload['capture']['settled_reservations']['one']=dict(status='PARTIALLY_FILLED',executedQty='.5',origQty='1')
    with pytest.raises(ValueError):
        available(payload,[dict(client_order_id='one',symbol='XUSDT',quantity='1',pressure_risk='.08')])


def test_fully_settled_protected_position_uses_future_loss_only():
    payload=parent()
    payload['capture']['local']['XUSDT']=dict(remaining_quantity='1',risk_stop_price='1',
        direction='short',algo_ids={'sl':'2'})
    payload['capture']['marks']['XUSDT']={'markPrice':'1'}
    payload['capture']['settled_reservations']['one']=dict(status='FILLED',symbol='XUSDT',
        clientOrderId='one',executedQty='1',origQty='1')
    result=available(payload,[dict(client_order_id='one',symbol='XUSDT',quantity='1',pressure_risk='.08')])
    assert D(result['risk_limit']) == D(result['gross_room'])-D('.02051')


def test_immutable_parent_hash_and_budget_math_must_match():
    payload=parent()
    payload['drawdown_budget']['risk_limit']='100'
    with pytest.raises(ValueError):
        available(payload)


def test_missing_new_contract_cannot_use_legacy_ready_gate():
    payload=parent();del payload['drawdown_budget']
    with pytest.raises(ValueError):
        available(payload)


def test_unmatched_pending_and_local_same_symbol_are_not_assumed_same_order():
    payload=parent()
    payload['capture']['local']['XUSDT']=dict(remaining_quantity='1',risk_stop_price='1',
        direction='short',algo_ids={'sl':'2'})
    payload['capture']['marks']['XUSDT']={'markPrice':'1'}
    result=available(payload,[dict(client_order_id='other',symbol='XUSDT',quantity='1',pressure_risk='.08')])
    assert D(result['risk_limit']) == 0


def test_exponent_risk_is_not_rounded_away_from_remaining_room():
    payload=parent()
    result=available(payload,[dict(client_order_id='tiny',symbol='XUSDT',quantity='1',pressure_risk='1e-1000')])
    assert D(result['risk_limit']) < D(result['gross_room'])
