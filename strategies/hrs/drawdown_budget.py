"""计算当前份额化权益的日内及滚动回撤余额；存量风险只计未来损失，不重置亏损锁。"""
from __future__ import annotations
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from typing import Any, Mapping

from .loss_gate import DAILY_LIMIT, ROLLING_LIMIT
from .risk_ledger import aware, decimal_value

VERSION = 'hrs_drawdown_budget_v1'
ZERO = Decimal(0)
ONE = Decimal(1)
# 对份额化估值的货币下限向上取整，防止循环小数误差放大开仓额度。
_MONEY_QUANTUM = Decimal('1e-18')


def _precision(values):
    span = max(value.adjusted() for value in values) - min(
        value.as_tuple().exponent for value in values) + 1
    return max(28, 4 * span + 16)



@dataclass(frozen=True)
class DrawdownBudget:
    account_id: str
    segment_id: str
    daily_segment_id: str
    rolling_segment_id: str
    ledger_version: int
    as_of: datetime
    equity: Decimal
    units: Decimal
    day_origin_nav: Decimal
    rolling_peak_nav: Decimal
    existing_incremental_risk: Decimal
    day_origin_nav_upper: Decimal
    rolling_peak_nav_upper: Decimal
    daily_floor_equity: Decimal
    rolling_floor_equity: Decimal
    daily_room: Decimal
    rolling_room: Decimal
    gross_room: Decimal
    risk_limit: Decimal
    daily_limit: Decimal = DAILY_LIMIT
    rolling_limit: Decimal = ROLLING_LIMIT
    version: str = VERSION

    def to_dict(self) -> dict:
        """固化确定性的十进制数和时间戳凭证。"""
        return {key: str(value) if isinstance(value, Decimal) else
                value.isoformat() if isinstance(value, datetime) else value
                for key, value in asdict(self).items()}


def build_drawdown_budget(*, equity: Decimal, units: Decimal,
                          rolling_peak_nav: Decimal, day_origin_nav: Decimal,
                          as_of: datetime, segment_id: str,
                          daily_segment_id: str, rolling_segment_id: str,
                          account_id: str, ledger_version: int,
                          existing_incremental_risk: Decimal = ZERO) -> DrawdownBudget:
    """扣除未来存量风险后，取现有 3% 日内及 6% 滚动约束的较小余额。

    调用方须证明峰值和当日原点来自同一有效账本；缺失或身份不符即拒绝。
    """
    aware(as_of, 'drawdown_budget')
    if (not isinstance(account_id, str) or not account_id.strip()
            or not isinstance(segment_id, str) or not segment_id.strip()
            or daily_segment_id != segment_id or rolling_segment_id != segment_id
            or type(ledger_version) is not int or ledger_version < 0):
        raise ValueError('invalid_drawdown_budget_identity')
    for key, value in (('equity', equity), ('units', units),
                       ('rolling_peak_nav', rolling_peak_nav), ('day_origin_nav', day_origin_nav)):
        decimal_value(value, key, positive=True)
    decimal_value(existing_incremental_risk, 'existing_incremental_risk')
    if existing_incremental_risk < ZERO:
        raise ValueError('negative_existing_incremental_risk')
    with localcontext() as context:
        # 账本 NAV 按默认 28 位有效数记录；加一单位末位误差覆盖向下舍入的真实比值。
        # 先按当前份额放大误差包络，再对货币下限取整，防止大份额下的误差放大。
        daily_ulp = Decimal(1).scaleb(day_origin_nav.adjusted() - 27)
        rolling_ulp = Decimal(1).scaleb(rolling_peak_nav.adjusted() - 27)
        values = (equity, units, day_origin_nav, rolling_peak_nav,
                  existing_incremental_risk, _MONEY_QUANTUM, daily_ulp, rolling_ulp)
        context.prec = _precision(values)
        daily_upper = day_origin_nav + daily_ulp
        rolling_upper = rolling_peak_nav + rolling_ulp
        daily_floor = (units * daily_upper * (ONE - DAILY_LIMIT)).quantize(
            _MONEY_QUANTUM, rounding=ROUND_CEILING).normalize()
        rolling_floor = (units * rolling_upper * (ONE - ROLLING_LIMIT)).quantize(
            _MONEY_QUANTUM, rounding=ROUND_CEILING).normalize()
        daily_room = (equity - daily_floor).quantize(
            _MONEY_QUANTUM, rounding=ROUND_FLOOR).normalize()
        rolling_room = (equity - rolling_floor).quantize(
            _MONEY_QUANTUM, rounding=ROUND_FLOOR).normalize()
        gross_room = min(daily_room, rolling_room)
        limit = max(ZERO, gross_room - existing_incremental_risk).quantize(
            _MONEY_QUANTUM, rounding=ROUND_FLOOR).normalize()
        return DrawdownBudget(account_id, segment_id, daily_segment_id, rolling_segment_id,
            ledger_version, as_of, equity, units, day_origin_nav, rolling_peak_nav,
            existing_incremental_risk, daily_upper, rolling_upper, daily_floor, rolling_floor, daily_room,
            rolling_room, gross_room, limit)


def calculate_incremental_open_position_risk(
    positions: Mapping[str, Mapping[str, Any]], *, marks: Mapping[str, Decimal],
    fee_rate: Decimal, pressure_slippage: Decimal,
) -> Decimal | None:
    """计算当前标记到压力止损的损失及退出费用，不再计过去浮亏和入场费用。

    单仓有利止损只能抵扣本仓费用，不能补贴其他持仓；保护或标记不全即拒绝。
    """
    if (not isinstance(positions, Mapping) or not isinstance(marks, Mapping)
            or not isinstance(fee_rate, Decimal) or not fee_rate.is_finite() or fee_rate < ZERO
            or not isinstance(pressure_slippage, Decimal) or not pressure_slippage.is_finite()
            or not ZERO <= pressure_slippage < ONE):
        return None
    total = ZERO
    for symbol, position in positions.items():
        try:
            quantity = Decimal(str(position.get('remaining_quantity')))
            stop = Decimal(str(position.get('risk_stop_price')))
            mark = marks.get(symbol)
            direction = position.get('direction')
            sl_id = position.get('algo_ids', {}).get('sl')
            for key, value in (('quantity', quantity), ('stop', stop), ('mark', mark)):
                decimal_value(value, key, positive=True)
            if direction not in ('long', 'short') or not sl_id:
                return None
            with localcontext() as context:
                context.prec = _precision((quantity, stop, mark, fee_rate, pressure_slippage, total))
                adverse_stop = stop * (ONE + pressure_slippage if direction == 'short'
                                       else ONE - pressure_slippage)
                price_loss = adverse_stop - mark if direction == 'short' else mark - adverse_stop
                total += max(ZERO, quantity * (price_loss + fee_rate * adverse_stop))
        except (ArithmeticError, ValueError, TypeError, AttributeError):
            return None
    return total
