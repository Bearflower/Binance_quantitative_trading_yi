"""从不可变权益父凭证和持久化预留计算新增风险额度。"""
from datetime import datetime
from decimal import Decimal, localcontext
import json

from .drawdown_budget import build_drawdown_budget, calculate_incremental_open_position_risk
from .equity_evidence import canonical


def _amount(value, *, positive=False):
    if isinstance(value, bool):
        raise ValueError('invalid drawdown amount')
    result = Decimal(str(value))
    if not result.is_finite() or result < 0 or (positive and result == 0):
        raise ValueError('invalid drawdown amount')
    return result


def available_drawdown_budget(parent, pending, *, account, digest, fee_rate, pressure_slippage):
    # 数值位数取自风险字段，精确累计，避免默认 Decimal 上下文低估存量风险。
    payload = json.loads(parent) if isinstance(parent, str) else parent
    try:
        capture=payload['capture']
        values=[fee_rate,pressure_slippage,payload['drawdown_budget']['gross_room']]
        for symbol,row in capture['local'].items():
            values.extend((row['remaining_quantity'],row['risk_stop_price'],capture['marks'][symbol]['markPrice']))
        values.extend(row['pressure_risk'] for row in pending)
        decimals=[Decimal(str(value)) for value in values]
        if any(not value.is_finite() for value in decimals):
            raise ValueError('nonfinite drawdown risk source')
        span=max(value.adjusted() for value in decimals)-min(value.as_tuple().exponent for value in decimals)+1
        precision=64+4*span
    except (KeyError,TypeError,AttributeError) as exc:
        raise ValueError('drawdown budget source unavailable') from exc
    with localcontext() as context:
        context.prec=max(context.prec,precision)
        return _available_drawdown_budget(payload,pending,account=account,digest=digest,
            fee_rate=fee_rate,pressure_slippage=pressure_slippage)


def _available_drawdown_budget(parent, pending, *, account, digest, fee_rate, pressure_slippage):
    """核实完整父凭证后，扣减后续持仓风险及尚未核实完成的订单。"""
    try:
        payload = json.loads(parent) if isinstance(parent, str) else parent
        if (canonical(payload)[1] != digest or payload['account_id'] != account
                or payload['result']['ready'] is not True or payload['result']['allowed'] is not True):
            raise ValueError('drawdown parent is not authorized')
        raw = payload['drawdown_budget']
        as_of = payload['as_of']
        as_of = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of
        budget = build_drawdown_budget(
            equity=_amount(raw['equity'], positive=True), units=_amount(raw['units'], positive=True),
            day_origin_nav=_amount(raw['day_origin_nav'], positive=True),
            rolling_peak_nav=_amount(raw['rolling_peak_nav'], positive=True),
            account_id=account, segment_id=payload['segment_id'],
            daily_segment_id=payload['segment_id'], rolling_segment_id=payload['segment_id'],
            ledger_version=payload['result']['ledger_version'], as_of=as_of,
        )
        if raw != budget.to_dict():
            raise ValueError('drawdown budget does not reproduce parent')
        capture = payload['capture']
        local = capture['local']
        marks = {symbol:_amount(capture['marks'][symbol]['markPrice'], positive=True) for symbol in local}
        local_risk = {}
        for symbol, position in local.items():
            risk = calculate_incremental_open_position_risk({symbol:position}, marks=marks,
                fee_rate=fee_rate, pressure_slippage=pressure_slippage)
            if risk is None:
                raise ValueError('drawdown current position risk unknown')
            local_risk[symbol] = risk
        reservations = {}
        seen = set()
        settled = capture.get('settled_reservations', {})
        for row in pending:
            identity, symbol = row['client_order_id'], row['symbol']
            if not isinstance(identity,str) or not identity or identity in seen:
                raise ValueError('drawdown duplicate reservation')
            seen.add(identity)
            risk = _amount(row['pressure_risk'], positive=True)
            proof = settled.get(identity)
            if proof is not None:
                if (proof['status'] != 'FILLED' or proof['symbol'] != symbol
                        or proof['clientOrderId'] != identity
                        or _amount(proof['executedQty'],positive=True) != _amount(row['quantity'],positive=True)
                        or _amount(proof['origQty'],positive=True) != _amount(row['quantity'],positive=True)):
                    raise ValueError('drawdown settlement not authenticated terminal full fill')
                if symbol in local:
                    # 已核原始入场成交与本地保护仓位重合；过去浮亏已在权益内。
                    continue
            reservations[symbol] = reservations.get(symbol, Decimal(0)) + risk
        exposure = dict(local_risk)
        for symbol, risk in reservations.items():
            exposure[symbol] = exposure.get(symbol, Decimal(0)) + risk
        existing = sum(exposure.values(), Decimal(0))
        available_at=payload['available_at']
        available_at=datetime.fromisoformat(available_at) if isinstance(available_at,str) else available_at
        return dict(version='hrs_drawdown_entry_v1', equity_evidence_sha256=digest,
            as_of=as_of.isoformat(),source_available_at=available_at.isoformat(),
            ledger_version=budget.ledger_version, segment_id=budget.segment_id,
            gross_room=str(budget.gross_room), local_future_risk={k:str(v) for k,v in local_risk.items()},
            pending_risk={k:str(v) for k,v in reservations.items()},
            existing_incremental_risk=str(existing), risk_limit=str(max(Decimal(0),budget.gross_room-existing)),
            fee_rate=str(fee_rate), pressure_slippage=str(pressure_slippage))
    except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise ValueError('drawdown budget source unavailable') from exc
