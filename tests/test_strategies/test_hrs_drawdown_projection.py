from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from strategies.hrs import equity_service
from strategies.hrs.risk_ledger import EquityCheckpoint

T = datetime(2026, 12, 2, 3, 21, 47, tzinfo=timezone.utc)


def source():
    units = D('32.043698480')
    state = SimpleNamespace(segment_id='segment', as_of=T, units=units,
                            equity=D('31.90640461'), nav=D('31.90640461') / units,
                            inception=T-timedelta(days=4))
    peak = EquityCheckpoint('segment', T-timedelta(days=4), D('33.853779799'), units,
                            D('33.853779799')/units)
    gate = SimpleNamespace(day=T.astimezone(equity_service.SHANGHAI).date(),
                           day_origin_nav=D('31.90640461')/units)
    return state, gate, [peak], {'account_id':'account', 'result':{'ledger_version':12}}


def test_corrected_peak_caps_live_risk_without_changing_threshold():
    state, gate, samples, evidence = source()
    result = equity_service._drawdown_budget_evidence(state, gate, samples, evidence)
    assert 0 <= D('0.08385159894')-D(result['gross_room']) <= D('1e-18')
    assert D(result['rolling_limit']) == D('.06')
    assert result['ledger_version'] == 12


def test_conservative_gap_peak_restricts_remaining_room():
    state, gate, samples, evidence = source()
    evidence['history_gap_bounds'] = {'bounds':[{'as_of':(T-timedelta(hours=1)).isoformat(),
                                               'high_nav':str(D('34')/state.units)}]}
    result = equity_service._drawdown_budget_evidence(state, gate, samples, evidence)
    assert 0 <= state.equity-D('34')*D('.94')-D(result['gross_room']) <= D('1e-18')


def test_daily_origin_from_previous_day_cannot_authorize():
    state, gate, samples, evidence = source()
    gate.day -= timedelta(days=1)
    with pytest.raises(ValueError):
        equity_service._drawdown_budget_evidence(state, gate, samples, evidence)


def test_future_or_other_segment_peak_cannot_authorize():
    state, gate, samples, evidence = source()
    samples.append(EquityCheckpoint('segment', T+timedelta(seconds=1), D('35'), state.units, D('35')/state.units))
    with pytest.raises(ValueError):
        equity_service._drawdown_budget_evidence(state, gate, samples, evidence)


@pytest.mark.asyncio
async def test_projection_budget_expires_at_shanghai_midnight():
    from unittest.mock import AsyncMock
    state, gate, samples, evidence=source()
    state.as_of=T.replace(hour=15,minute=59,second=50)
    evidence.update(as_of=state.as_of,available_at=state.as_of,segment_id='segment',capture={})
    result=dict(ready=True,allowed=True,reasons=[],ledger_version=12)
    evidence['result']=result
    service=object.__new__(equity_service.HrsEquityService)
    service.account='account';service.clock=lambda:state.as_of
    connection=SimpleNamespace(execute=AsyncMock())
    projection=await service._projection(connection,8,result,evidence,budget_sources=(state,gate,samples))
    midnight=state.as_of.replace(hour=16,minute=0,second=0)
    assert projection['valid_until']==midnight


@pytest.mark.asyncio
async def test_consumer_denies_cross_day_parent_before_loading_risk_sources():
    from unittest.mock import AsyncMock
    from shared.entry_risk_policy import RiskPolicyStore, EntryDenied
    at=T.replace(hour=15,minute=59,second=50)
    connection=SimpleNamespace(fetchrow=AsyncMock(return_value=dict(ready=True,allowed=True,
        as_of=at,checked_at=at+timedelta(seconds=11),valid_until=at+timedelta(seconds=120))),
        fetch=AsyncMock(return_value=[]))
    store=object.__new__(RiskPolicyStore);store.account='account'
    with pytest.raises(EntryDenied) as failure:
        await store._drawdown_on_connection(connection,fee_rate=D('.0005'),pressure_slippage=D('.02'))
    assert failure.value.reason_code=='hrs_drawdown_parent_unavailable'
    connection.fetch.assert_not_awaited()
