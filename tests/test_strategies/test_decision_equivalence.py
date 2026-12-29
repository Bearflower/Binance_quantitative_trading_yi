"""固定重构前的入口行为。仅回放本地数据，执行、时钟与外部读写均用替身。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from strategies.btc_eth import strategy as original
from strategies.btc_eth_aggressive import strategy as aggressive
from strategies.grid.execution.planner import (
    ExchangeFilters, HardLimits, PlanLimitExceeded, PlannedOrder, build_plan,
)
from strategies.grid.grid_calculator import CapitalFeasibility, DynamicGridParams, GridMode
from strategies.hrs.strategy import HRSStrategy
from strategies.new_coin import strategy as coin


def test_grid_fixed_plan_and_whole_plan_limit():
    params = DynamicGridParams(D(90), D(110), 4, GridMode.ARITHMETIC,
                               D("85.09"), D("114.91"), D(".05"), D(5))
    inputs = (params, CapitalFeasibility(True, 4, D("1.4"), "STRUCT"), D(100),
              ExchangeFilters(D(".1"), D(".01"), D(".01"), D(5)),
              HardLimits(D(30), D(150), 4, 5))
    plan = build_plan(*inputs, margin_budget_usdt=D(30))
    assert plan.levels == (D(90), D(95), D(100), D(105), D(110))
    assert plan.orders == (PlannedOrder(0, "BUY", D(90), D(".3")),
                           PlannedOrder(1, "BUY", D(95), D(".3")),
                           PlannedOrder(3, "SELL", D(105), D(".3")),
                           PlannedOrder(4, "SELL", D(110), D(".3")))
    assert (plan.max_notional_usdt, plan.max_margin_usdt) == (120, 24)
    assert (plan.stop_loss_low, plan.stop_loss_high) == (85, 115)
    with pytest.raises(PlanLimitExceeded, match="whole-plan notional"):
        build_plan(*inputs)


@pytest.mark.parametrize("module", [original, aggressive], ids=["原版", "激进版"])
@pytest.mark.parametrize("position, direction, price, steps, reason", [
    (None, "LONG", None, ["open"], None),
    ({"current_quantity": 0, "tp1_hit": True}, "SHORT", None, ["open"], None),
    ({"tp1_hit": True}, "SHORT", None, [], "反向信号拒绝加仓"),
    ({"tp1_hit": True}, "LONG", None, [], "已进入分批止盈，拒绝加仓"),
    ({"tp2_hit": True}, "LONG", None, [], "已进入分批止盈，拒绝加仓"),
    ({}, "LONG", 100, ["price"], "持仓浮亏，拒绝加仓"),
    ({"direction": "SHORT"}, "SHORT", 101, ["price"], "持仓浮亏，拒绝加仓"),
    ({"direction": "SHORT"}, "SHORT", 99, ["price", "add"], None),
    ({}, "LONG", 101, ["price", "add"], None),
    # 旧规则保留对无报价和无入场价的处理，且后者不得发起行情读取。
    ({}, "LONG", None, ["price", "add"], None),
    ({"entry_price": None}, "LONG", None, ["add"], None),
])
async def test_mtpcs_dispatch(module, position, direction, price, steps, reason, monkeypatch):
    strategy = object.__new__(module.BTCEthStrategy)
    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    signal = {"symbol": "BTCUSDT", "direction": direction}
    pos = SimpleNamespace(current_quantity=D(".2"), direction="LONG", entry_price=D(100),
                          tp1_hit=False, tp2_hit=False)
    vars(pos).update(position or {})
    strategy.positions = {} if position is None else {"BTCUSDT": pos}
    strategy.frequency_controller = SimpleNamespace(state_ready=True)
    events = Mock()
    strategy.circuit_breaker = events.breaker
    events.breaker.load_index = AsyncMock(return_value=None)
    events.breaker.guard.return_value = (True, None)
    monkeypatch.setattr(module, "floor_index_hour", lambda: 42)
    expected = [call.breaker.load_index(42), call.breaker.guard(direction, "BTCUSDT", None, None)]
    if module is aggressive:
        events.policy = AsyncMock(return_value=True)
        monkeypatch.setattr(module, "entry_allowed", events.policy)
        expected.insert(0, call.policy(strategy, "btc_eth_aggressive"))
        events.stop_gate = AsyncMock(return_value=(True, ""))
        strategy._stop_entry_gate = events.stop_gate
        if steps == ["open"]:
            expected.append(call.stop_gate("BTCUSDT"))
    events.price = AsyncMock(return_value=price)
    events.open = AsyncMock(return_value=True)
    events.add = AsyncMock(return_value=True)
    strategy._get_current_price = events.price
    strategy._open_new_position = events.open
    strategy._add_position = events.add
    calls = {"price": call.price("BTCUSDT"), "open": call.open(signal),
             "add": call.add("BTCUSDT", pos, signal)}
    assert await strategy.execute_signal(signal) is (reason is None)
    assert events.mock_calls == expected + [calls[step] for step in steps]
    expected_signal = {"symbol": "BTCUSDT", "direction": direction}
    if reason:
        expected_signal["skip_reason"] = reason
        details = {
            "反向信号拒绝加仓": {"position_direction": "LONG", "signal_direction": "SHORT"},
            "已进入分批止盈，拒绝加仓": {"tp1_hit": pos.tp1_hit, "tp2_hit": pos.tp2_hit},
            "持仓浮亏，拒绝加仓": {"direction": direction, "entry_price": 100.0},
        }
        logger.info.assert_called_once_with(f"BTCUSDT {reason}", **details[reason],
                                            grade=None, score=None)
    assert signal == expected_signal


@pytest.mark.parametrize("ready, allowed, breaker, reason", [
    (None, True, True, "frequency state unavailable"),
    (True, False, True, "entry risk policy denies new risk"),
    (True, True, False, "组合级熔断拦截开仓"),
    (True, True, True, "STOP journal intent unresolved"),
])
async def test_aggressive_veto_before_open(ready, allowed, breaker, reason, monkeypatch):
    strategy = object.__new__(aggressive.BTCEthStrategy)
    strategy.frequency_controller = SimpleNamespace(state_ready=ready)
    policy = AsyncMock(return_value=allowed)
    monkeypatch.setattr(aggressive, "entry_allowed", policy)
    strategy.circuit_breaker = SimpleNamespace(load_index=AsyncMock(return_value=None),
                                               guard=Mock(return_value=(breaker, None)))
    strategy.positions = {}
    strategy._stop_entry_gate = AsyncMock(return_value=(False, "STOP journal intent unresolved"))
    signal = {"symbol": "BTCUSDT", "direction": "LONG"}
    assert await strategy.execute_signal(signal) is False
    assert signal["skip_reason"] == reason
    assert policy.await_count == int(ready is True)
    assert strategy.circuit_breaker.load_index.await_count == int(bool(ready and allowed))
    assert strategy._stop_entry_gate.await_count == int(bool(ready and allowed and breaker))


async def test_hrs_buckets_keep_references_order_and_origin():
    strategy = object.__new__(HRSStrategy)
    strategy.config = {"emm": {"execution_mode": "execute"}}
    strategy._is_shadow_entry_mode = Mock(wraps=strategy._is_shadow_entry_mode)
    short = [{"symbol": sym, "direction": "short"} for sym in "ABCD"]
    long = [{"symbol": sym, "direction": "long"} for sym in "EFG"]
    short[0].update(entry_mode="semi_emm", signal_origin="shadow_scoring")
    short[2].update(entry_mode="emm")
    short[3].update(entry_mode="lv_rm")
    long[0].update(entry_mode="lv_rm", signal_origin="nonempty_pool")
    long[1].update(entry_mode="lv_rm", signal_origin="empty_pool")
    strategy.candidate_pool = SimpleNamespace(get_short_candidates=list, get_long_candidates=list)
    events = Mock()
    events.log = AsyncMock()
    events.filter = AsyncMock(side_effect=[short, long])
    events.resolve = AsyncMock()
    events.shadow = AsyncMock()
    events.summary = AsyncMock()
    strategy._log_signal_to_db = events.log
    strategy._filter_timeout_signals = events.filter
    strategy._resolve_conflicts = events.resolve
    strategy._execute_shadow_signals = events.shadow
    strategy._send_cycle_summary = events.summary
    await strategy._finalize_and_execute_signals(short, long, ["pool"])
    assert strategy._is_shadow_entry_mode.call_args_list == [
        call("semi_emm", "shadow_scoring"), call("standard", None), call("emm", None),
        call("lv_rm", None), call("lv_rm", "nonempty_pool"), call("lv_rm", "empty_pool"),
        call("standard", None),
    ]
    prod_short, prod_long = [short[1], short[2]], [long[0], long[2]]
    shadow_short, shadow_long = [short[0], short[3]], [long[1]]
    assert events.mock_calls == [
        *(call.log(s["symbol"], s["direction"], s) for s in short + long),
        call.filter(short, "short"), call.filter(long, "long"),
        call.resolve(prod_short, prod_long), call.shadow(shadow_short, shadow_long),
        call.summary(prod_short + shadow_short, prod_long + shadow_long, ["pool"], [], []),
    ]
    for received, expected in zip(events.resolve.await_args.args + events.shadow.await_args.args,
                                  (prod_short, prod_long, shadow_short, shadow_long)):
        assert all(a is b for a, b in zip(received, expected))


NOW = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def new_coin(monkeypatch):
    clock = Mock()
    clock.now.return_value = NOW
    monkeypatch.setattr(coin, "datetime", clock)
    strategy = object.__new__(coin.NewCoinStrategy)
    strategy.positions = {}
    strategy.config = {}
    strategy.traded_symbols = []
    strategy.blacklist = []
    strategy.last_trade_date = NOW.date() - timedelta(days=1)
    strategy.daily_trade_count = 2
    strategy._check_pause_status = AsyncMock(return_value=False)
    strategy._save_state = AsyncMock()
    strategy.trading_executor = SimpleNamespace(position_tracking={},
        execute_short=AsyncMock(return_value=(None, "成交未知")))
    return strategy


@pytest.mark.parametrize("stage, reason", [
    ("pending", "平仓盈亏待完整确认，暂缓新增风险"),
    ("pause", "策略连续亏损暂停中"),
    ("both", "该币种已交易过，不可重复开仓"),
    ("blocked", "币种在永久黑名单中"),
    ("limit", "今日开仓已达上限(2/2)"),
    ("zero", "今日开仓已达上限(0/0)"),
    ("unknown", "成交未知"),
])
async def test_new_coin_admission_before_execution(new_coin, stage, reason):
    strategy = new_coin
    if stage == "pending":
        strategy.positions["Z"] = {"settlement_pending": True}
    strategy._check_pause_status.return_value = stage in ("pending", "pause")
    if stage in ("pause", "both"):
        strategy.traded_symbols = ["A"]
    if stage in ("both", "blocked"):
        strategy.blacklist = ["A"]
    if stage == "limit":
        strategy.last_trade_date = NOW.date()
    if stage == "zero":
        strategy.config = {"trading": {"daily_trade_limit": 0}}
    before = (strategy.last_trade_date, strategy.daily_trade_count)
    signal = {"symbol": "A", "market_data": {"current_price": 7}}
    assert await strategy.execute_signal(signal) == (False, reason)
    assert strategy._check_pause_status.await_count == int(stage != "pending")
    assert strategy.trading_executor.execute_short.await_count == int(stage == "unknown")
    strategy._save_state.assert_not_awaited()
    expected = (NOW.date(), 0) if stage in ("unknown", "zero") else before
    assert (strategy.last_trade_date, strategy.daily_trade_count) == expected


@pytest.mark.parametrize("first, second, shadow, success", [
    (11, None, False, False), (10, 11, False, False),
    (10, 10, False, True), (11, 12, True, True),
])
async def test_new_coin_recheck_fixed_high_and_fill(new_coin, first, second, shadow, success):
    strategy = new_coin
    strategy.config = {"scoring": {"rebound_check": {"shadow": {"enabled": shadow}}}}
    signal = {"symbol": "A", "breakout_reference": {"breakout_reference_high": 10}}
    strategy._fetch_fresh_ticker = AsyncMock(side_effect=[
        (coin.FreshQuote(D(value), None, 0, 1, "request_span"), None)
        for value in (first, second) if value is not None
    ])

    async def submit(**kwargs):
        assert kwargs["current_price"] == first
        quote, rejection = await kwargs["entry_guard"]()
        if rejection:
            return None, rejection
        assert quote.price == second
        strategy.trading_executor.position_tracking["A"] = {"entry_price": 9}
        return {"orderId": 5}, ""

    strategy.trading_executor.execute_short.side_effect = submit
    ok, reason = await strategy.execute_signal(signal)
    assert ok is success
    assert strategy._fetch_fresh_ticker.await_count == (1 if second is None else 2)
    assert strategy._save_state.await_count == int(success)
    assert strategy.daily_trade_count == int(success)
    assert strategy.traded_symbols == (["A"] if success else [])
    if success:
        assert reason == ""
        assert strategy.positions["A"] == {"entry_price": 9, "order_id": 5,
                                           "entry_time": NOW.isoformat(), "score": None}
        if shadow:
            assert strategy._shadow_rebound_rejects["A"]["real_price"] == 12
    else:
        assert reason.startswith("反弹放弃" if second is None else "执行前反弹放弃")
        assert not strategy.positions


@pytest.mark.parametrize("high", [0, -1])
async def test_new_coin_nonpositive_reference_keeps_quote(new_coin, high):
    quote = coin.FreshQuote(D("10"), None, 0, 1, "request_span")
    new_coin._fetch_fresh_ticker = AsyncMock(return_value=(quote, None))
    signal = {"symbol": "A", "breakout_reference": {"breakout_reference_high": high}}
    assert await new_coin._fetch_fresh_price_and_check_rebound(signal) == (quote, None, None, high)
