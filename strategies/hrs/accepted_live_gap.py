"""Prove a post-acceptance HRS sampling gap from signed fills and closed marks.

This path never changes the accepted PM prefix. It values every closed minute
with the inventory at that minute and retains conservative OHLC bounds for all
intervening entry/exit and income orderings. A partial current minute remains
covered by the ordinary 120-second live sampling allowance.
"""
from datetime import timedelta
from decimal import Decimal

from .equity_evidence import EvidenceBlocked, number, order_key, order_owners, owned_fill_positions
from .equity_history_gap import MINUTE, BOUND_QUANTUM, _bars_by_close, _require, mark_scope, _bound_replay, _inventory_at
from .risk_ledger import EquityCheckpoint


KIND = 'accepted_live_mark_gap_v1'
MAX_BARS = 1000


def _held(account, ledger, at, fills, orders, opening, *, replay=None):
    inventory = _inventory_at(replay, account, ledger, at, fills, orders, opening)
    return {symbol: (qty, basis) for (owner, symbol), (qty, basis) in inventory.items()
            if owner == 'hrs' and qty}


def plan_live_gap(account, ledger, left, right, fills, orders, opening, *, replay=None):
    """Validate the full source once, then enter the synchronous pure graph."""
    _bound_replay(replay,account,ledger,fills,orders,opening)
    return _plan_live_gap(account,ledger,left,right,fills,orders,opening,replay=replay)


def _plan_live_gap(account, ledger, left, right, fills, orders, opening, *, replay=None):
    """Identify every possibly occupied symbol and reject unproved economics."""
    _require(left.segment_id == right.segment_id == ledger.segment_id
             and ledger.inception <= left.as_of < right.as_of <= ledger.as_of
             and right.as_of-left.as_of > 2*MINUTE, 'live_checkpoint_identity')
    _require(left.units == right.units and not any(
        left.as_of < flow.occurred_at <= right.as_of for flow in ledger.cash_flows),
        'live_cash_flow')
    for event in ledger.incomes:
        _require(event.verified is True and event.segment_id == ledger.segment_id
                 and event.kind in {'fee', 'funding', 'realized_pnl'}
                 and event.amount.is_finite() and (event.kind != 'fee' or event.amount <= 0),
                 'live_income_unproven')
    owners = replay.owner_map if replay is not None else order_owners(account, orders)
    changes = [row for row in fills if left.as_of < row['trade_time_utc'] <= right.as_of]
    symbols = set(_held(account, ledger, left.as_of, fills, orders, opening,replay=replay))
    seen = {}
    for row in changes:
        key = order_key(account, row)
        owner = owners.get(key)
        if owner == {'hrs'}:
            identity = (row['symbol'], str(row['trade_id']))
            _require(identity not in seen or seen[identity] == row,
                     'live_fill_identity')
            seen[identity] = row
            symbols.add(row['symbol'])
        elif row['symbol'] in symbols or owner and 'hrs' in owner:
            raise EvidenceBlocked('history_gap_live_fill_owner')
    symbols.update(_held(account, ledger, right.as_of, fills, orders, opening,replay=replay))
    _require(bool(symbols), 'live_empty_inventory')
    # Another strategy's fill in a covered symbol can invalidate the one-way
    # position path even if the HRS positions at both endpoints happen to agree.
    _require(all(owners.get(order_key(account, row)) == {'hrs'}
                 for row in changes if row['symbol'] in symbols), 'live_fill_owner')
    first, end = mark_scope(left.as_of, right.as_of)
    count = (end-first)//MINUTE * len(symbols)
    _require(0 < count <= MAX_BARS, 'live_source_budget')
    return dict(left=left.as_of.isoformat(), right=right.as_of.isoformat(),
                symbols=sorted(symbols))


def _checked_bars(item):
    from datetime import datetime
    left, right = (datetime.fromisoformat(item[key]) for key in ('left', 'right'))
    _require(set(item['bars']) == set(item['symbols']), 'live_bar_symbols')
    return left, right, {symbol: _bars_by_close(rows, left, right)
                         for symbol, rows in item['bars'].items()}


def reconstruct_live_gap(account, ledger, item, fills, orders, opening, units,
                         available_at):
    left, right, bars = _checked_bars(item)
    first, end = mark_scope(left, right)
    restored = []
    retained = {}
    cursor = first + MINUTE
    while cursor < right:
        held = _held(account, ledger, cursor, fills, orders, opening)
        _require(set(held) <= set(bars), 'live_inventory_symbols')
        cash = ledger.cash_allocation-sum(
            flow.amount for flow in ledger.cash_flows if flow.occurred_at > cursor)
        income = sum((event.amount for event in ledger.incomes if event.occurred_at <= cursor), Decimal(0))
        unrealized = Decimal(0)
        for symbol, (qty, basis) in held.items():
            bar, mark = bars[symbol][cursor]
            retained[f'{symbol}:{int(cursor.timestamp()*1000)}'] = {
                'bar': bar, 'source': '/fapi/v1/markPriceKlines',
                'available_at': available_at}
            unrealized += qty*(mark-basis)
        equity = number(cash+income+unrealized, 'history_gap_live_equity', positive=True)
        restored.append(EquityCheckpoint(ledger.segment_id, cursor, equity, units, equity/units))
        cursor += MINUTE
    _require(bool(restored) and restored[-1].as_of >= right-MINUTE,
             'live_tail_uncovered')
    return tuple(restored), retained


def _matched_trade_cash(account, ledger, left, right, fills, owners):
    """只有原始成交和同毫秒损益金额完全吻合时才关联前后状态。"""
    from collections import defaultdict
    expected = defaultdict(Decimal)
    seen = {}
    stamps = set()
    for row in fills:
        at = row['trade_time_utc']
        if not left < at <= right or owners.get(order_key(account, row)) != {'hrs'}:
            continue
        identity = (row['symbol'], str(row['trade_id']))
        if identity in seen:
            if seen[identity] != row:
                return False
            continue
        seen[identity] = row
        if at in stamps:
            return False
        stamps.add(at)
        if row.get('realized_pnl') is None or row.get('commission') is None:
            return False
        realized = number(row['realized_pnl'], 'live_trade_realized')
        fee = number(row['commission'], 'live_trade_fee')
        if fee < 0 or (fee and row.get('commission_asset') != 'USDT'):
            return False
        if realized:
            expected[(at, 'realized_pnl')] += realized
        if fee:
            expected[(at, 'fee')] -= fee
    actual = defaultdict(Decimal)
    for event in ledger.incomes:
        if left < event.occurred_at <= right:
            if event.kind == 'funding' or event.verified is not True:
                return False
            actual[(event.occurred_at, event.kind)] += event.amount
    return bool(seen) and dict(actual) == dict(expected)


def live_gap_envelopes(account, ledger, item, fills, orders, opening, units, *, match_trade_cash=True, replay=None):
    """Validate the full source once, then enter the synchronous pure graph."""
    _bound_replay(replay,account,ledger,fills,orders,opening)
    return _live_gap_envelopes(account,ledger,item,fills,orders,opening,units,match_trade_cash=match_trade_cash,replay=replay)


def _live_gap_envelopes(account, ledger, item, fills, orders, opening, units, *, match_trade_cash=True, replay=None):
    """Overapproximate every intraminute portfolio state, including entries."""
    left, right, bars = _checked_bars(item)
    owners = replay.owner_map if replay is not None else order_owners(account, orders)
    first, end = mark_scope(left, right)
    coupled = match_trade_cash and _matched_trade_cash(account, ledger, left, right, fills, owners)
    bounds = []
    close = first + MINUTE
    while close <= end:
        lo, hi = max(left, close-MINUTE), min(right, close)
        if lo >= hi:
            close += MINUTE
            continue
        changes = sorted({row['trade_time_utc'] for row in fills
                          if lo < row['trade_time_utc'] <= hi
                          and owners.get(order_key(account, row)) == {'hrs'}})
        state_times = [lo]
        states = [_held(account, ledger, lo, fills, orders, opening,replay=replay)]
        for at in changes:
            state_times.extend((at-BOUND_QUANTUM, at))
            states.append(_held(account, ledger, at-BOUND_QUANTUM, fills, orders, opening,replay=replay))
            states.append(_held(account, ledger, at, fills, orders, opening,replay=replay))
        state_times.append(hi)
        states.append(_held(account, ledger, hi, fills, orders, opening,replay=replay))
        _require(all(set(state) <= set(bars) for state in states),
                 'live_envelope_inventory')
        cash = ledger.cash_allocation-sum(
            flow.amount for flow in ledger.cash_flows if flow.occurred_at > lo)
        prior = sum((event.amount for event in ledger.incomes if event.occurred_at <= lo), Decimal(0))
        during = [event.amount for event in ledger.incomes if lo < event.occurred_at <= hi]
        income_low = prior+sum((value for value in during if value < 0), Decimal(0))
        income_high = prior+sum((value for value in during if value > 0), Decimal(0))
        lows, highs = [], []
        for at, state in zip(state_times, states):
            low, high = cash+income_low, cash+income_high
            if coupled:
                # 平仓前只计浮盈亏，平仓后才计该笔已实现损益和手续费。
                income = sum((event.amount for event in ledger.incomes
                              if event.occurred_at <= at), Decimal(0))
                low = high = cash + income
            for symbol, (qty, basis) in state.items():
                bar, _ = bars[symbol][close]
                upper = number(bar[2], 'live_bar_high', positive=True)
                lower = number(bar[3], 'live_bar_low', positive=True)
                low += qty*((lower if qty > 0 else upper)-basis)
                high += qty*((upper if qty > 0 else lower)-basis)
            lows.append(low)
            highs.append(high)
        bound = dict(as_of=(hi-BOUND_QUANTUM).isoformat(),
                     source_units=str(units),
                     low_nav=str(number(min(lows), 'live_bound_low', positive=True)/units),
                     high_nav=str(number(max(highs), 'live_bound_high', positive=True)/units))
        if coupled:
            bound['valuation_method'] = 'matched_trade_cash_states_v2'
        bounds.append(bound)
        close += MINUTE
    return bounds
