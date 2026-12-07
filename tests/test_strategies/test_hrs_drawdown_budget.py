"""Remaining drawdown room is an absolute ceiling, including minimum lots."""
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal as D
import importlib
import json

import pytest
from strategies.hrs import risk_budget as risk


def inputs(**overrides):
    values = dict(allocation=D(1000), entry_price=D(10), stop_price=D(11),
                  direction='short', existing_open_risk=D(0), leverage=D(2),
                  remaining_margin=D(100), qty_step=D('.01'), min_qty=D('.01'),
                  min_notional=D('.1'), fee_rate=D('.001'), pressure_slippage=D('.01'),
                  take_profit_prices=(D(9), D(8)))
    values.update(overrides)
    return values


@pytest.mark.parametrize('version', [risk.STRICT, risk.FLOOR])
def test_absolute_cap_clamps_both_versions_and_rounds_down(version):
    result = risk.assess_entry(**inputs(), budget_version=version, drawdown_risk_limit=D('.08'))
    assert result.allowed
    assert result.risk_limit == D('.08')
    assert result.worst_loss <= D('.08')
    assert result.budget_inputs['drawdown_risk_limit'] == D('.08')
    with pytest.raises(TypeError):
        result.budget_inputs['drawdown_risk_limit'] = D(100)
    encoded = json.loads(json.dumps(asdict(result), default=str))
    assert risk.assess_budget_inputs(encoded['budget_inputs']) == result


@pytest.mark.parametrize('version', [risk.STRICT, risk.FLOOR])
@pytest.mark.parametrize('cap', [D(0), D(-1), D('NaN'), D('Infinity'), True, '.1'])
def test_invalid_or_exhausted_cap_blocks_new_risk(version, cap):
    result = risk.assess_entry(**inputs(), budget_version=version, drawdown_risk_limit=cap)
    assert not result.allowed


@pytest.mark.parametrize('minimum_risk,room', [
    ('0.94128421410', '.08385159894'), ('0.715067595960', '.13818464894')])
def test_historical_minimum_lots_cannot_raise_drawdown_cap(minimum_risk, room):
    # One unit's exact stressed loss represents the captured ARIA/JCT minimum.
    result = risk.assess_entry(**inputs(entry_price=D(1), stop_price=D(1)+D(minimum_risk),
        min_qty=D(1), qty_step=D(1), min_notional=D('.1'), fee_rate=D(0),
        pressure_slippage=D(0), take_profit_prices=(D('.9'), D('.8'))),
        budget_version=risk.FLOOR, drawdown_risk_limit=D(room))
    assert not result.allowed
    assert result.reason == 'minimum_order_exceeds_drawdown_budget'
    assert result.minimum_risk == D(minimum_risk)
    assert result.risk_limit == D(room)


def core():
    assert importlib.util.find_spec('strategies.hrs.drawdown_budget') is not None
    return importlib.import_module('strategies.hrs.drawdown_budget')


def budget_inputs(**overrides):
    values = dict(equity=D('31.90640461'), units=D(1),
        rolling_peak_nav=D('33.853779799'), day_origin_nav=D(32),
        existing_incremental_risk=D(0), as_of=datetime(2026,12,7,tzinfo=timezone.utc),
        segment_id='s1', daily_segment_id='s1', rolling_segment_id='s1',
        account_id='account', ledger_version=3)
    values.update(overrides)
    return values


def test_drawdown_budget_uses_unitized_daily_and_rolling_floors():
    result = core().build_drawdown_budget(**budget_inputs())
    assert D('31.82255301106') <= result.rolling_floor_equity <= D('31.822553011060000001')
    assert result.rolling_room == result.gross_room == result.risk_limit
    assert D('.083851598939999999') <= result.risk_limit <= D('.08385159894')
    assert D('31.04') <= result.daily_floor_equity <= D('31.040000000000000001')
    assert D(json.loads(json.dumps(result.to_dict()))['risk_limit']) == result.risk_limit
    doubled = core().build_drawdown_budget(**budget_inputs(units=D(2), equity=D('63.81280922')))
    assert abs(doubled.risk_limit - 2 * result.risk_limit) <= D('1e-18')


def test_existing_incremental_risk_and_daily_room_each_constrain_cap():
    result = core().build_drawdown_budget(**budget_inputs(existing_incremental_risk=D('.04')))
    assert D('.043851598939999999') <= result.risk_limit <= D('.04385159894')
    daily = core().build_drawdown_budget(**budget_inputs(day_origin_nav=D('32.89')))
    assert daily.risk_limit == daily.daily_room
    assert D('.003104609999999999') <= daily.risk_limit <= D('.00310461')
    exhausted = core().build_drawdown_budget(**budget_inputs(existing_incremental_risk=D(1)))
    assert exhausted.risk_limit == 0


@pytest.mark.parametrize('changes', [dict(segment_id=''), dict(daily_segment_id='other'),
    dict(rolling_segment_id='other'), dict(equity=D('NaN')), dict(units=D(0)),
    dict(existing_incremental_risk=D(-1)), dict(as_of=datetime(2026,12,7))])
def test_invalid_budget_evidence_fails_closed(changes):
    with pytest.raises(ValueError):
        core().build_drawdown_budget(**budget_inputs(**changes))


def position(**overrides):
    values = dict(remaining_quantity='2', entry_price='1', risk_stop_price='11',
                  direction='short', algo_ids={'sl':'sl-id'})
    values.update(overrides)
    return values


def test_incremental_risk_counts_only_future_mark_to_stop_and_exit_fee():
    calculate = core().calculate_incremental_open_position_risk
    assert calculate({'X':position()}, marks={'X':D(10)}, fee_rate=D('.001'),
                     pressure_slippage=D('.01')) == D('2.24222')
    # Favorable future stop PnL offsets its own exit fee, never another position risk.
    assert calculate({'X':position()}, marks={'X':D(12)}, fee_rate=D('.001'),
                     pressure_slippage=D(0)) == D(0)
    assert calculate({'X':position(direction='long',risk_stop_price='9')},
                     marks={'X':D(10)}, fee_rate=D('.001'), pressure_slippage=D(0)) == D('2.018')


@pytest.mark.parametrize('changes,marks', [(dict(remaining_quantity='0'), {'X':D(10)}),
    (dict(direction='bad'), {'X':D(10)}), (dict(algo_ids={}), {'X':D(10)}),
    ({},{}), ({},{'X':D('NaN')}), (dict(risk_stop_price='NaN'), {'X':D(10)})])
def test_incremental_risk_requires_complete_protected_marked_positions(changes,marks):
    assert core().calculate_incremental_open_position_risk({'X':position(**changes)},
        marks=marks, fee_rate=D('.001'), pressure_slippage=D('.01')) is None


def test_repeating_nav_rounding_never_grants_fractional_extra_headroom():
    values = budget_inputs(units=D('32.043698480'))
    values['rolling_peak_nav'] = D('33.853779799') / values['units']
    values['day_origin_nav'] = D(32) / values['units']
    result = core().build_drawdown_budget(**values)
    assert result.gross_room <= D('.08385159894')
    assert result.to_dict()['daily_limit'] == '0.03'
    assert result.to_dict()['rolling_limit'] == '0.06'


def test_capped_strict_preserves_sub_context_stop_loss_and_rejects_minimum():
    result = risk.assess_entry(**inputs(entry_price=D(1),
        stop_price=D('2.0000000000000000000000000001'), fee_rate=D(0),
        pressure_slippage=D(0), min_qty=D(1), qty_step=D(1), min_notional=D('.1'),
        take_profit_prices=(D('.9'),D('.8')), take_profit_ratios=(D(1),D(0))),
        drawdown_risk_limit=D(1))
    assert not result.allowed


def test_incremental_risk_never_rounds_sub_context_future_loss_down():
    value = core().calculate_incremental_open_position_risk(
        {'X':position(remaining_quantity='1',risk_stop_price='2.0000000000000000000000000001')},
        marks={'X':D(1)}, fee_rate=D(0), pressure_slippage=D(0))
    assert value == D('1.0000000000000000000000000001')


def test_nav_rounding_envelope_scales_with_units_even_for_huge_equity():
    from decimal import localcontext
    # A 28-significant-digit ledger NAV may have rounded the true ratio down.
    # With huge units that invisible quotient error becomes material money.
    value = core().build_drawdown_budget(**budget_inputs(equity=D('1e30'),
        units=D('1e30'), rolling_peak_nav=D(1), day_origin_nav=D(1)))
    with localcontext() as context:
        context.prec = 100
        true_peak_equity = D('1e30') + D(10)
        assert value.rolling_floor_equity >= true_peak_equity * D('.94')
    assert D(value.to_dict()['rolling_peak_nav_upper']) > D(1)
