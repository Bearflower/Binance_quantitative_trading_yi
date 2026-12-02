from decimal import Decimal as D

import pytest

from backtest.grid.research.realtime_counterfactual import Candle, run_frozen_grid


def bar(t, o, h, l, c, **kw):
    return Candle(t, *map(D, map(str, (o, h, l, c))), **kw)


def test_completed_pair_deducts_both_maker_fees():
    result = run_frozen_grid(
        [bar(0, 105, 105, 99, 100), bar(60000, 100, 111, 100, 110)],
        [D(100), D(110)],
        [(0, "BUY", D(1))],
        path="LH",
        terminal_price=D(110),
    )
    assert result["net_pnl"] == D("9.958")
    assert result["fees"] == D(".042")
    assert result["quantity"] == 0


def test_warning_uses_next_minute_open_and_cancels_further_entries():
    result = run_frozen_grid(
        [bar(0, 105, 105, 99, 99), bar(60000, 98, 120, 95, 110)],
        [D(100), D(110)],
        [(0, "BUY", D(1))],
        path="LH",
        warning_ms=30000,
        terminal_price=D(110),
    )
    assert result["exit_ms"] == 60000
    assert result["net_pnl"] == D("-2.069")
    assert len(result["fills"]) == 2


def test_unknown_intrabar_path_is_reported_as_two_results():
    args = ([bar(0, 105, 111, 99, 105)], [D(100), D(110)], [(0, "BUY", D(1))])
    low_first = run_frozen_grid(*args, path="LH", terminal_price=D(105))
    high_first = run_frozen_grid(*args, path="HL", terminal_price=D(105))
    assert low_first["net_pnl"] == D("9.958")
    assert high_first["net_pnl"] == D("4.9275")


def test_funding_at_exit_boundary_is_not_evaded():
    result = run_frozen_grid(
        [bar(0, 105, 105, 99, 100), bar(60000, 101, 102, 100, 101)],
        [D(100), D(110)],
        [(0, "BUY", D(1))],
        path="LH",
        warning_ms=30000,
        funding_rates={60000: D(".001")},
        terminal_price=D(101),
    )
    assert result["funding"] == D("-.101")
    assert result["net_pnl"] == D(".8285")


def test_gap_is_not_silently_replayed():
    with pytest.raises(ValueError, match="gap"):
        run_frozen_grid(
            [bar(0, 105, 106, 104, 105), bar(120000, 105, 106, 104, 105)],
            [D(100), D(110)],
            [],
            terminal_price=D(105),
        )


def test_stop_uses_mark_and_ambiguous_stop_requires_tick_replay():
    with pytest.raises(ValueError, match="stop"):
        run_frozen_grid(
            [bar(0, 105, 110, 80, 100, mark_low=D(89))],
            [D(100), D(110)],
            [],
            stop_low=D(90),
            terminal_price=D(100),
        )
    result = run_frozen_grid(
        [bar(0, 105, 110, 80, 100, mark_low=D(95))],
        [D(100), D(110)],
        [],
        stop_low=D(90),
        terminal_price=D(100),
    )
    assert result["net_pnl"] == 0


def test_pause_preserves_pair_exit_but_does_not_reopen_after_it():
    result = run_frozen_grid(
        [bar(0, 105, 105, 99, 100), bar(60000, 105, 111, 99, 100)],
        [D(100), D(110)],
        [(0, "BUY", D(1))],
        path="HL",
        warning_ms=30000,
        warning_action="pause_entries",
        terminal_price=D(100),
    )
    assert result["net_pnl"] == D("9.958")
    assert result["quantity"] == 0
    assert len(result["fills"]) == 2


def test_short_close_and_positive_funding_sign():
    result = run_frozen_grid(
        [bar(0, 105, 111, 105, 110), bar(60000, 101, 102, 100, 101)],
        [D(100), D(110)],
        [(1, "SELL", D(1))],
        path="LH",
        warning_ms=30000,
        funding_rates={60000: D(".001")},
        terminal_price=D(101),
    )
    assert result["funding"] == D(".101")
    assert result["net_pnl"] == D("9.0285")
    assert result["quantity"] == 0


def test_unfundable_zero_quantity_cannot_become_a_simulated_order():
    with pytest.raises(ValueError, match="seed"):
        run_frozen_grid(
            [bar(0, 105, 106, 104, 105)],
            [D(100), D(110)],
            [(0, "BUY", D(0))],
            terminal_price=D(105),
        )
