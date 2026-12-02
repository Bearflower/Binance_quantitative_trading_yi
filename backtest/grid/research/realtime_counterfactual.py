"""Local research only: static, frozen order ladder; never a live executor.

Both OHLC paths must be evaluated. This deliberately rejects mark-stop touches:
minute bars cannot establish the ordering or execution price of such a stop.
It does not reproduce adaptive shifts, exchange queues or partial fills.
"""

from dataclasses import dataclass
from decimal import Decimal as D


@dataclass(frozen=True)
class Candle:
    at: int
    open: D
    high: D
    low: D
    close: D
    mark_open: D | None = None
    mark_low: D | None = None
    mark_high: D | None = None
    mark_close: D | None = None


def run_frozen_grid(
    candles,
    levels,
    seeds,
    *,
    path="LH",
    warning_ms=None,
    terminal_price,
    maker_fee=D(".0002"),
    taker_fee=D(".0005"),
    slippage=D(0),
    funding_rates=None,
    stop_low=None,
    stop_high=None,
    warning_action="exit"
):
    """Replay supplied real ladder prices/quantities with explicit research assumptions.

    Each seed alternates between its original level and the adjacent paired level.
    At a warning, cancel the book and flatten at the next minute's OPEN; no
    same-minute close/high/low is used as a known execution price.
    Terminal flattening gives both paths the same cash P&L basis.
    """
    candles = list(candles)
    if (
        not candles
        or path not in ("LH", "HL")
        or warning_action not in ("exit", "pause_entries")
    ):
        raise ValueError("empty candles or invalid path")
    if any(b.at - a.at != 60000 for a, b in zip(candles, candles[1:])):
        raise ValueError("minute candle gap or duplicate")
    if any(a >= b for a, b in zip(levels, levels[1:])):
        raise ValueError("levels must increase")
    if any(
        min(c.open, c.close) < c.low or max(c.open, c.close) > c.high for c in candles
    ):
        raise ValueError("invalid OHLC")
    if any(not 0 <= x < 1 for x in (maker_fee, taker_fee, slippage)):
        raise ValueError("invalid transaction costs")
    book = {}
    cycle_open = {}
    for token, (index, side, qty) in enumerate(seeds):
        if (
            side not in ("BUY", "SELL")
            or qty <= 0
            or not 0 <= index < len(levels)
            or not 0 <= index + (1 if side == "BUY" else -1) < len(levels)
        ):
            raise ValueError("invalid seed")
        book[token] = (index, side, qty)
        cycle_open[token] = False
    cash = qty = fees = funding = peak = drawdown = max_abs_qty = D(0)
    fills, trace = [], []
    closed = False
    paused = handled_warning = False
    warning_quantity = None
    warning_at = None if warning_ms is None else (warning_ms // 60000 + 1) * 60000
    exit_ms = exit_price = exit_qty = None

    def fill(side, amount, price, rate, at, role):
        nonlocal cash, qty, fees, max_abs_qty
        fee = amount * price * rate
        cash += amount * price * (1 if side == "SELL" else -1) - fee
        qty += amount * (1 if side == "BUY" else -1)
        fees += fee
        max_abs_qty = max(max_abs_qty, abs(qty))
        fills.append(
            dict(at=at, role=role, side=side, qty=amount, price=price, fee=fee)
        )

    def flatten(price, at, role):
        nonlocal exit_ms, exit_price, exit_qty, closed
        exit_ms, exit_qty = at, qty
        exit_price = price * (1 - slippage if qty > 0 else 1 + slippage)
        if qty:
            fill(
                "SELL" if qty > 0 else "BUY", abs(qty), exit_price, taker_fee, at, role
            )
        book.clear()
        closed = True

    previous = candles[0].open
    for candle in candles:
        mark_open = candle.mark_open if candle.mark_open is not None else candle.open
        payment = -qty * mark_open * (funding_rates or {}).get(candle.at, D(0))
        funding += payment
        cash += payment
        if (
            not closed
            and not handled_warning
            and warning_at is not None
            and candle.at >= warning_at
        ):
            warning_quantity = qty
            handled_warning = True
            if warning_action == "exit":
                flatten(candle.open, candle.at, "WARNING_EXIT")
            else:
                paused = True
                book = {
                    token: order for token, order in book.items() if cycle_open[token]
                }
        if not closed:
            mark_low = candle.mark_low if candle.mark_low is not None else candle.low
            mark_high = (
                candle.mark_high if candle.mark_high is not None else candle.high
            )
            if (stop_low is not None and mark_low <= stop_low) or (
                stop_high is not None and mark_high >= stop_high
            ):
                raise ValueError(
                    "mark stop touched; intrabar stop requires tick replay"
                )
            points = (
                [candle.open, candle.low, candle.high, candle.close]
                if path == "LH"
                else [candle.open, candle.high, candle.low, candle.close]
            )
            for target in points:
                rising = target > previous
                side = "SELL" if rising else "BUY"
                candidates = [
                    (token, order)
                    for token, order in book.items()
                    if order[1] == side
                    and (
                        previous < levels[order[0]] <= target
                        if rising
                        else target <= levels[order[0]] < previous
                    )
                ]
                candidates.sort(key=lambda item: levels[item[1][0]], reverse=not rising)
                for token, (index, side, amount) in candidates:
                    fill(side, amount, levels[index], maker_fee, candle.at, "LIMIT")
                    cycle_open[token] = not cycle_open[token]
                    if paused and not cycle_open[token]:
                        del book[token]
                    else:
                        book[token] = (
                            index + (1 if side == "BUY" else -1),
                            "SELL" if side == "BUY" else "BUY",
                            amount,
                        )
                previous = target
        mark_close = (
            candle.mark_close if candle.mark_close is not None else candle.close
        )
        equity = cash + qty * mark_close
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        trace.append(dict(at=candle.at + 60000, equity=equity, quantity=qty))
    if not closed:
        flatten(terminal_price, candles[-1].at + 60000, "TERMINAL_EXIT")
    drawdown = max(drawdown, peak - cash)
    trace.append(dict(at=candles[-1].at + 60000, equity=cash, quantity=qty))
    return dict(
        net_pnl=cash,
        fees=fees,
        funding=funding,
        quantity=qty,
        max_abs_qty=max_abs_qty,
        minute_close_drawdown=drawdown,
        fills=fills,
        trace=trace,
        exit_ms=exit_ms,
        exit_price=exit_price,
        exit_quantity=exit_qty,
        warning_quantity=warning_quantity,
    )
