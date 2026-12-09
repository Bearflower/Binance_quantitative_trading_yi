import asyncio
import json
import time
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shared.binance_api import BinanceAPIError, BinanceClient
from strategies.grid.execution.engine import GridEngine
from strategies.grid.execution.main import ExecutorService
from strategies.grid.execution.read_recovery import (
    ProtectedReadRecovery,
    ExchangeReadUnavailable,
    READ_PAUSE,
)
from strategies.grid.execution.request_budget import GridBinanceClient
from strategies.grid.execution.store import DecisionStore, migrate


@pytest.fixture
def protected(tmp_path):
    path = tmp_path / "read.sqlite"
    migrate(path)
    store = DecisionStore(path)
    store.bind_account("classic:test")
    epoch = store.create_epoch(
        "read-test",
        levels=(D("1691.92"), D("1710.19")),
        stop_loss_low=D(1500),
        stop_loss_high=D(1900),
    )
    store.prepare_order(epoch, 0, "ENTRY", "BUY", D("1691.92"), D(".064"), "eg-entry")
    store.record_order("eg-entry", "1", "FILLED", D(".064"))
    store.record_fill("eg-entry", "1", "101", D(".064"), D("1691.92"))
    store.conn.execute(
        "INSERT INTO protection VALUES('eg-s-read',?,'SELL','1500','NEW','3')", (epoch,)
    )
    store.set_engine_state("ACTIVE")
    engine = GridEngine(store, AsyncMock())
    recovery = ProtectedReadRecovery(engine)
    now = int(time.time() * 1000)
    from strategies.grid.execution.risk import beijing_day

    store.record_equity_checkpoint(
        beijing_day(now),
        D(300),
        D(300),
        D(300),
        now,
        verified=True,
        transfer_fingerprint="none",
    )
    stop = dict(
        symbol="ETHUSDT",
        clientAlgoId="eg-s-read",
        algoId=3,
        side="SELL",
        triggerPrice="1500",
        algoStatus="NEW",
        closePosition=True,
        workingType="MARK_PRICE",
        orderType="STOP_MARKET",
        positionSide="BOTH",
    )
    recovery.record_verified(stop, now)
    yield store, engine, recovery, now, stop
    store.close()


def test_transient_read_pauses_without_changing_orders_or_protection(protected):
    store, engine, r, now, _ = protected
    before = [dict(row) for row in store.conn.execute("select * from protection")]
    assert r.defer(ExchangeReadUnavailable("quota", api_code=-1003), now_ms=now + 1)
    assert (
        store.engine_state()["state"] == "PAUSED"
        and store.engine_state()["lock_reason"] == READ_PAUSE
    )
    assert store.active_epoch_id() == 1
    assert before == [
        dict(row) for row in store.conn.execute("select * from protection")
    ]
    assert not engine.exchange.close_position.called


def test_deadline_survives_restart_and_retries_cannot_extend_it(protected):
    store, engine, r, now, _ = protected
    err = ExchangeReadUnavailable("timeout")
    assert r.defer(err, now_ms=now)
    deadline = r.active()["deadline_ms"]
    restarted = ProtectedReadRecovery(engine)
    assert restarted.defer(err, now_ms=now + 100000)
    assert restarted.active()["deadline_ms"] == deadline == now + 180000
    assert not restarted.defer(err, now_ms=deadline)
    assert store.engine_state()["state"] == "LOCKED"


@pytest.mark.parametrize("change", ["stale", "missing", "wrong_side", "id_changed"])
def test_no_hold_without_recent_matching_native_protection(protected, change):
    store, engine, r, now, _ = protected
    if change == "stale":
        now += 90001
    if change == "missing":
        store.conn.execute("UPDATE protection SET status='CANCELED'")
    if change == "wrong_side":
        store.conn.execute("UPDATE protection SET side='BUY'")
    if change == "id_changed":
        store.conn.execute("UPDATE protection SET exchange_algo_id='99'")
    assert not r.defer(ExchangeReadUnavailable("timeout"), now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"


def test_two_fresh_checks_restore_original_epoch_not_a_new_grid(protected):
    store, engine, r, now, stop = protected
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    r.record_verified(stop, now + 1000)
    assert not r.confirm_recovery(now_ms=now + 1000)
    r.record_verified(stop, now + 6000)
    assert r.confirm_recovery(now_ms=now + 6000)
    assert store.engine_state()["state"] == "ACTIVE" and store.active_epoch_id() == 1
    assert r.active() is None


def test_real_lock_cannot_be_replaced_or_automatically_cleared(protected):
    store, engine, r, now, stop = protected
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    store.set_engine_state("LOCKED", "risk: daily_usdt")
    r.record_verified(stop, now + 1000)
    assert not r.confirm_recovery(now_ms=now + 1000)
    assert not r.defer(ExchangeReadUnavailable("timeout"), now_ms=now + 6000)
    assert store.engine_state()["lock_reason"] == "risk: daily_usdt"


def test_interrupted_raw_fill_is_durable_and_deduplicated(protected):
    store, engine, r, now, _ = protected
    event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": {"c": "eg-entry", "t": 101, "x": "TRADE", "l": ".064", "z": ".064"},
    }
    assert r.defer(ExchangeReadUnavailable("timeout"), event=event, now_ms=now)
    assert r.defer(ExchangeReadUnavailable("timeout"), event=event, now_ms=now + 1)
    again = ProtectedReadRecovery(engine)
    assert again.events() == [event]
    again.ack_event(event)
    assert again.events() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_only_read_errors_are_typed_and_writes_remain_uncertain(
    monkeypatch, method
):
    monkeypatch.setattr(
        BinanceClient,
        "_request_once",
        AsyncMock(side_effect=BinanceAPIError(-1003, "private-secret")),
    )
    client = GridBinanceClient("test", "test", use_unified_account=False)
    try:
        with pytest.raises(
            ExchangeReadUnavailable if method == "GET" else BinanceAPIError
        ) as error:
            await client._request_once(method, "/fapi/v1/openAlgoOrders")
        if method == "GET":
            assert "private-secret" not in str(error.value)
    finally:
        await client.close()


def make_service(protected):
    from strategies.grid.execution.risk import RiskAssessment, RiskStatus

    store, engine, r, now, stop = protected
    engine.read_recovery = r
    service = ExecutorService.__new__(ExecutorService)
    service.guard = asyncio.Lock()
    service.store = store
    service.engine = engine
    service.read_recovery = r
    service.stream = SimpleNamespace(ready=True, down_since_ms=None)
    service._write_heartbeat = lambda t: None
    service._risk = AsyncMock(return_value=RiskAssessment(RiskStatus.ALLOW, ()))
    service.filters = SimpleNamespace(
        step_size=D(".001"), min_qty=D(".001"), min_notional=D("5")
    )
    service._last_risk_ms = now
    service._risk_result = None

    def _fake_cancel_order(client_id):
        order = store.get_order(client_id) if callable(getattr(store, 'get_order', None)) else None
        if order is None:
            # 使用第一个活跃订单兜底
            active = store.active_orders()
            order = active[0] if active else {
                "client_order_id": client_id,
                "exchange_order_id": "0",
                "executed_qty": "0",
                "quantity": "0.128",
            }
        return {
            "clientOrderId": order["client_order_id"],
            "orderId": order.get("exchange_order_id", "0"),
            "executedQty": str(order.get("executed_qty", "0")),
            "status": "CANCELED",
        }

    ex = SimpleNamespace(
        open_orders=AsyncMock(return_value=[]),
        open_stops=AsyncMock(return_value=[stop]),
        position=AsyncMock(
            return_value=[
                dict(symbol="ETHUSDT", positionSide="BOTH", positionAmt=".064")
            ]
        ),
        query_stop=AsyncMock(return_value=stop),
        close_position=AsyncMock(),
        cancel_order=AsyncMock(side_effect=lambda cid: _fake_cancel_order(cid)),
    )
    engine.exchange = ex
    return service, ex


@pytest.mark.asyncio
async def test_real_reconcile_and_idle_boundary_preserve_then_resume_grid(
    protected, monkeypatch
):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    assert await engine.reconcile()
    assert r.get("grid_read_verified")["stop"]["algoId"] == 3
    ex.open_stops.side_effect = ExchangeReadUnavailable("quota", api_code=-1003)
    assert await service._on_idle() is False
    assert r.active() and store.engine_state()["state"] == "PAUSED"
    ex.close_position.assert_not_awaited()
    ex.open_stops.side_effect = None
    clock = [int(time.time() * 1000) + 1000]
    monkeypatch.setattr(time, "time", lambda: clock[0] / 1000)
    await service.tick()
    assert r.active()
    clock[0] += 6000
    await service.tick()
    assert store.engine_state()["state"] == "ACTIVE" and store.active_epoch_id() == 1
    ex.close_position.assert_not_awaited()


@pytest.mark.asyncio
async def test_event_failure_before_normalization_is_durable_at_service_boundary(
    protected,
):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    await engine.reconcile()
    event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": dict(
            s="ETHUSDT",
            c="eg-entry",
            i=1,
            S="BUY",
            x="TRADE",
            X="FILLED",
            l=".064",
            z=".064",
            L="1691.92",
            t=101,
        ),
    }
    engine.normalize_order_event = AsyncMock(
        side_effect=ExchangeReadUnavailable("timeout")
    )
    service._signal_stale = lambda t: False
    assert await service._on_event(event) is False
    assert r.events() == [event] and r.active()
    assert len(store.all_fills()) == 1
    ex.close_position.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_exit_intent_wins_even_when_its_first_read_fails(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    ex.query_stop.side_effect = ExchangeReadUnavailable("timeout")
    with pytest.raises(ExchangeReadUnavailable):
        await engine.exit_all(1, trigger="signal_exit:EXTREME_STRONG_TREND")
    assert store.engine_state()["state"] == "EXITING"
    assert not r.defer(ExchangeReadUnavailable("timeout"), now_ms=now + 1)
    assert not r.active()


def test_initial_hold_requires_recent_verified_risk_checkpoint(protected):
    store, engine, r, now, stop = protected
    store.conn.execute("DELETE FROM equity_checkpoint")
    assert not r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"


@pytest.mark.asyncio
async def test_cooldown_read_fails_fast_without_waiting_or_sending_http(monkeypatch):
    upstream = AsyncMock()
    monkeypatch.setattr(BinanceClient, "_request_once", upstream)
    client = GridBinanceClient("test", "test", use_unified_account=False)
    client.request_budget.cooldown_until = time.monotonic() + 60
    try:
        with pytest.raises(ExchangeReadUnavailable):
            await asyncio.wait_for(
                client._request_once("GET", "/fapi/v1/openAlgoOrders"), 0.2
            )
        upstream.assert_not_awaited()
    finally:
        await client.close()


def test_read_failure_between_checks_resets_recovery_confirmation(protected):
    store, engine, r, now, stop = protected
    err = ExchangeReadUnavailable("quota")
    r.defer(err, now_ms=now)
    r.record_verified(stop, now + 1000)
    assert not r.confirm_recovery(now_ms=now + 1000)
    r.defer(err, now_ms=now + 2000)
    r.record_verified(stop, now + 7000)
    assert not r.confirm_recovery(now_ms=now + 7000)
    r.record_verified(stop, now + 13000)
    assert r.confirm_recovery(now_ms=now + 13000)


def test_clock_moving_back_cannot_extend_persisted_hold(protected):
    store, engine, r, now, stop = protected
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    assert r.expire(now - 1)
    assert store.engine_state()["state"] == "LOCKED"


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [429, 500, 503])
async def test_real_http_status_survives_generic_api_error_for_reads(
    monkeypatch, http_status
):
    from strategies.grid.execution.request_budget import _HTTP_STATUS

    async def server(*args, **kwargs):
        _HTTP_STATUS.set(http_status)
        raise BinanceAPIError(-9999, "private url")

    monkeypatch.setattr(BinanceClient, "_request_once", server)
    client = GridBinanceClient("test", "test", use_unified_account=False)
    try:
        with pytest.raises(ExchangeReadUnavailable):
            await client._request_once("GET", "/fapi/v1/account")
        assert _HTTP_STATUS.get() is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_authentication_error_is_not_downgraded_to_a_hold(monkeypatch):
    monkeypatch.setattr(
        BinanceClient,
        "_request_once",
        AsyncMock(side_effect=BinanceAPIError(-2015, "auth rejected")),
    )
    client = GridBinanceClient("test", "test", use_unified_account=False)
    try:
        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/account")
    finally:
        await client.close()


def test_pause_reason_change_cannot_reset_unresolved_deadline(protected):
    store, engine, r, now, stop = protected
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    store.set_engine_state("PAUSED", "user stream disconnected")
    assert r.defer(ExchangeReadUnavailable("timeout"), now_ms=now + 10000)
    assert r.active()["deadline_ms"] == now + 180000
    store.set_engine_state("ACTIVE")
    assert r.active()  # Persisted hold still fences submissions.


@pytest.mark.asyncio
async def test_risk_reader_defer_uses_protected_hold_without_reusing_allow(protected):
    from strategies.grid.execution.risk_tracker import RiskTracker
    from strategies.grid.execution.risk import RiskLimits

    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    ex.account_info = AsyncMock(side_effect=ExchangeReadUnavailable("quota"))
    tracker = RiskTracker(store, ex, RiskLimits(D(15), D(30)))
    service._risk = lambda t: tracker.assess(t)
    assert await service.tick() is False
    assert r.active() and service._risk_result is None
    ex.close_position.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_risk_data_still_exits_instead_of_read_hold(protected):
    from strategies.grid.execution.risk import RiskAssessment, RiskStatus

    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    service._risk = AsyncMock(
        return_value=RiskAssessment(RiskStatus.UNKNOWN_LOCKED, ("account_transfer",))
    )
    engine.exit_all = AsyncMock(return_value=False)
    await service.tick()
    assert store.engine_state()["state"] == "LOCKED"
    assert store.engine_state()["lock_reason"] == "risk: account_transfer"
    engine.exit_all.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_expired_read_hold_takes_exit_path(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    hold = r.active()
    hold["started_ms"] = now - 180001
    hold["deadline_ms"] = now - 1
    r.put("grid_read_hold", hold)
    engine.exit_all = AsyncMock(return_value=False)
    service._risk = AsyncMock(
        side_effect=ExchangeReadUnavailable("risk read still unavailable")
    )
    await service.tick()
    assert store.engine_state()["state"] == "LOCKED"
    assert "beyond protected window" in store.engine_state()["lock_reason"]
    engine.exit_all.assert_awaited_once_with(1)
    service._risk.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_exit_signal_does_not_wait_for_read_recovery(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    store.pending_decisions = lambda: [
        dict(state="EXTREME_STRONG_TREND", executable=True, calculated_at_ms=now)
    ]
    engine.exit_all = AsyncMock(return_value=False)
    await service.tick()
    engine.exit_all.assert_awaited_once_with(
        1, trigger="signal_exit:EXTREME_STRONG_TREND"
    )
    service._risk.assert_not_awaited()


def test_hold_and_interrupted_event_commit_atomically(protected, monkeypatch):
    store, engine, r, now, stop = protected
    event = {"e": "ORDER_TRADE_UPDATE", "o": {"c": "eg-entry", "t": 101}}

    def broken(*args):
        raise OSError("simulated journal write failure")

    monkeypatch.setattr(store, "set_engine_state", broken)
    with pytest.raises(OSError):
        r.defer(ExchangeReadUnavailable("quota"), event=event, now_ms=now)
    assert r.get("grid_read_hold") is None and r.events() == []
    assert store.engine_state()["state"] == "ACTIVE"


def test_restart_requires_two_new_checks_not_one_old_check(protected):
    store, engine, r, now, stop = protected
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    r.record_verified(stop, now + 1000)
    assert not r.confirm_recovery(now_ms=now + 1000)
    again = ProtectedReadRecovery(engine)
    again.record_verified(stop, now + 6000)
    assert not again.confirm_recovery(now_ms=now + 6000)
    again.record_verified(stop, now + 12000)
    assert again.confirm_recovery(now_ms=now + 12000)


@pytest.mark.asyncio
async def test_protection_read_failure_does_not_invent_missing_stop(protected):
    from strategies.grid.execution.fills import ProtectionCoordinator

    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    ex.open_stops.side_effect = ExchangeReadUnavailable("quota")
    with pytest.raises(ExchangeReadUnavailable):
        await ProtectionCoordinator(store, ex).ensure(1, D(".064"), D(1500), D(1900))
    assert store.engine_state()["state"] == "ACTIVE"


@pytest.mark.asyncio
async def test_unavailable_stop_readback_after_unknown_delete_remains_uncertain():
    from strategies.grid.execution.exchange import (
        ClassicGridExchange,
        StopCancellationUncertain,
    )

    client = SimpleNamespace(
        use_unified_account=False,
        _request_once=AsyncMock(side_effect=BinanceAPIError(-2011, "unknown")),
    )
    ex = ClassicGridExchange(client)
    ex.query_stop = AsyncMock(
        side_effect=[
            dict(clientAlgoId="eg-s-test", algoStatus="NEW"),
            ExchangeReadUnavailable("quota"),
        ]
    )
    with pytest.raises(StopCancellationUncertain):
        await ex.cancel_stop("eg-s-test")


@pytest.mark.asyncio
async def test_unknown_ordinary_delete_readback_does_not_become_read_hold(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    store.prepare_order(1, 1, "REVERSE", "SELL", D("1710.19"), D(".064"), "eg-reverse")
    store.record_order("eg-reverse", "2", "NEW", D(0))
    ex.cancel_order = AsyncMock(side_effect=BinanceAPIError(-2011, "unknown"))
    ex.query_order = AsyncMock(side_effect=ExchangeReadUnavailable("quota"))
    assert not await engine.pause(1, stop_loss_low=D(1500), stop_loss_high=D(1900))
    assert store.engine_state()["state"] == "LOCKED"
    assert not r.active()


@pytest.mark.asyncio
async def test_pause_and_recovery_notices_are_durable_across_restart(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    service.alert_sender = AsyncMock(return_value=True)
    r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    await service._alert_if_needed()
    service2, ex2 = make_service(protected)
    service2.alert_sender = AsyncMock(return_value=True)
    await service2._alert_if_needed()
    service2.alert_sender.assert_not_awaited()
    r.record_verified(stop, now + 1000)
    r.confirm_recovery(now_ms=now + 1000)
    r.record_verified(stop, now + 6000)
    assert r.confirm_recovery(now_ms=now + 6000)
    await service2._read_notice_if_needed()
    assert service2.alert_sender.await_count == 1
    await service2._read_notice_if_needed()
    assert service2.alert_sender.await_count == 1


@pytest.mark.asyncio
async def test_deferred_read_is_unhealthy_until_verification_completes(tmp_path):
    from strategies.grid.execution.main import healthcheck

    path = tmp_path / "heartbeat.json"
    path.write_text(
        json.dumps(
            dict(
                updated_at_ms=int(time.time() * 1000),
                state="PAUSED",
                risk_status="ALLOW",
                stream_ready=True,
                read_deferred=True,
            )
        )
    )
    assert healthcheck({"GRID_EXECUTION_HEARTBEAT": str(path)}) == 1


@pytest.mark.asyncio
async def test_persisted_exit_does_not_wait_for_risk_reads(protected):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    store.set_engine_state("EXITING", "signal_exit:EXTREME_STRONG_TREND")
    engine.exit_all = AsyncMock(return_value=False)
    service._risk = AsyncMock(
        side_effect=ExchangeReadUnavailable("risk read unavailable")
    )
    await service.tick()
    engine.exit_all.assert_awaited_once_with(1)
    service._risk.assert_not_awaited()


@pytest.mark.asyncio
async def test_replayed_new_trade_is_recorded_once_before_hold_can_resume(
    protected, monkeypatch
):
    store, engine, r, now, stop = protected
    service, ex = make_service(protected)
    await engine.reconcile()
    store.prepare_order(1, 1, "ENTRY", "BUY", D("1710.19"), D(".010"), "eg-new")
    store.record_order("eg-new", "2", "NEW", D(0))
    event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": dict(
            s="ETHUSDT",
            c="eg-new",
            i=2,
            S="BUY",
            x="TRADE",
            X="FILLED",
            l=".010",
            z=".010",
            L="1710.19",
            t=102,
        ),
    }
    original = engine.normalize_order_event
    engine.normalize_order_event = AsyncMock(
        side_effect=ExchangeReadUnavailable("timeout")
    )
    service._signal_stale = lambda t: False
    await service._on_event(event)
    assert len(store.all_fills()) == 1 and r.events() == [event]
    engine.normalize_order_event = original
    ex.position.return_value = [
        dict(symbol="ETHUSDT", positionSide="BOTH", positionAmt=".074")
    ]
    ex.query_order = AsyncMock(
        return_value=dict(
            clientOrderId="eg-new", orderId=2, status="FILLED", executedQty=".010"
        )
    )
    clock = [int(time.time() * 1000) + 1000]
    monkeypatch.setattr(time, "time", lambda: clock[0] / 1000)
    await service.tick()
    assert len(store.all_fills()) == 2 and r.events() == [] and r.active()
    clock[0] += 6000
    await service.tick()
    assert store.engine_state()["state"] == "ACTIVE" and len(store.all_fills()) == 2
    ex.close_position.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "position,side,stop_side", [(".064", "SELL", "SELL"), ("-.064", "BUY", "BUY")]
)
async def test_read_hold_with_live_orders_exits_when_user_stream_also_drops(
    protected, position, side, stop_side
):
    store, engine, r, now, stop = protected
    if position.startswith("-"):
        store.conn.execute("UPDATE order_intent SET side='SELL'")
        store.conn.execute("UPDATE protection SET side='BUY',trigger_price='1900'")
        stop.update(side="BUY", triggerPrice="1900")
        r.record_verified(stop, now)
    service, ex = make_service(protected)
    store.prepare_order(1, 1, "ENTRY", side, D("1710.19"), D(".128"), "eg-opening")
    store.record_order("eg-opening", "2", "NEW", D(0))
    # 首次 hold：保护已验证 → PAUSE（原语义不变）
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    service.stream.ready = False
    # 为 visibility_lost 提供 down_since_ms（刚刚断流，视为宽限内）
    service.stream.down_since_ms = now
    engine.exit_all = AsyncMock(return_value=False)
    # visibility_lost 在新语义下：保护有效 + 宽限内 → 返回 False，不走 exit
    await service._on_disconnect()
    assert store.engine_state()["state"] == "PAUSED" and r.active()
    engine.exit_all.assert_not_awaited()


def test_blind_hold_with_protection_pauses_instead_of_locking_on_stream_drop(protected):
    """新语义：保护已验证时，即使有普通挂单 + 断流也 PAUSE 不锁（宽限内）。"""
    store, engine, r, now, stop = protected
    store.prepare_order(1, 1, "ENTRY", "BUY", D("1600"), D(".010"), "eg-more-long")
    store.record_order("eg-more-long", "2", "NEW", D(0))
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=False,
                   stream_down_since_ms=now)
    assert store.engine_state()["state"] == "PAUSED"
    assert r.active()


def test_blind_hold_with_invalid_protection_still_locks_on_stream_drop(protected, caplog):
    """保护已失效（CANCELED）+ 断流 → LOCK，谓词 protection_not_verified。"""
    store, engine, r, now, stop = protected
    store.prepare_order(1, 1, "ENTRY", "BUY", D("1600"), D(".010"), "eg-more-long")
    store.record_order("eg-more-long", "2", "NEW", D(0))
    # 让保护失效
    store.conn.execute("UPDATE protection SET status='CANCELED'")
    caplog.set_level("ERROR")
    assert not r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=False,
                       stream_down_since_ms=now)
    assert store.engine_state()["state"] == "LOCKED"
    # LOCK 日志里应包含命中谓词
    locked = [rec for rec in caplog.records if rec.levelname == "ERROR" and "protection_not_verified" in rec.message]
    assert locked, "LOCK 日志应包含 protection_not_verified"


def test_blind_hold_can_preserve_existing_stop_with_no_ordinary_orders(protected):
    store, engine, r, now, stop = protected
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=False)
    assert r.active() and not r.visibility_lost()


def test_unbackfilled_execution_cannot_prove_native_stop_direction(protected):
    store, engine, r, now, stop = protected
    store.prepare_order(
        1, 1, "ENTRY", "SELL", D("1710.19"), D(".128"), "eg-filled-short"
    )
    store.record_order("eg-filled-short", "2", "FILLED", D(".128"))
    assert not r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"


@pytest.mark.asyncio
async def test_pre_post_read_failure_discards_only_its_unsent_reverse_draft(protected):
    store, engine, r, now, stop = protected
    engine.read_recovery = r
    engine.check_limits = AsyncMock(side_effect=ExchangeReadUnavailable("quota"))
    filters = SimpleNamespace(step_size=D(".001"), min_qty=D(".001"), min_notional=D(5))
    with pytest.raises(ExchangeReadUnavailable):
        await engine._replenish("eg-entry", (D("1691.92"), D("1710.19")), filters)
    assert not store.active_orders()
    assert store.conn.execute("SELECT count(*) FROM pair").fetchone()[0] == 0
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now)
    assert store.active_epoch_id() == 1

def test_collected_fill_is_durable_before_processing_and_bounded(protected):
    store,engine,r,now,stop=protected
    event={'e':'ORDER_TRADE_UPDATE','o':{'c':'eg-entry','i':1,'t':102}}
    r.collect_event(event)
    restarted=ProtectedReadRecovery(engine)
    assert restarted.events()==[event]
    for i in range(255):r.collect_event(dict(event,E=i))
    with pytest.raises(RuntimeError,match='backlog'):r.collect_event(dict(event,E=9999))
    assert store.engine_state()['state']=='LOCKED'

@pytest.mark.asyncio
async def test_no_reverse_submission_before_stream_reconciliation(protected):
    store,engine,r,now,stop=protected
    engine.submission_allowed=lambda:False
    engine.exchange.mark_price=AsyncMock()
    assert await engine._replenish('eg-entry',(D('1691.92'),D('1710.19')),None)
    engine.exchange.mark_price.assert_not_awaited()
    assert not store.active_orders()

@pytest.mark.asyncio
async def test_live_collector_allows_protected_reconnect_hold_without_trading_ready(protected,tmp_path):
    store,engine,r,now,stop=protected
    store.prepare_order(1,1,'REVERSE','SELL',D('1710.19'),D('.064'),'eg-reverse')
    store.record_order('eg-reverse','2','NEW',D(0))
    s=ExecutorService.__new__(ExecutorService);s.store=store;s.engine=engine;s.exchange=engine.exchange;s.guard=asyncio.Lock();s.read_recovery=r
    s.stream=SimpleNamespace(ready=False,collecting=True)
    s.settings=SimpleNamespace(expected_leverage=5)
    s.exchange.verify_account=AsyncMock(side_effect=ExchangeReadUnavailable('quota'))
    s._write_heartbeat=lambda _:None
    with pytest.raises(ExchangeReadUnavailable):await s._on_reconnect()
    assert r.active() and store.engine_state()['state']=='PAUSED'
    assert not s.stream.ready and store.active_epoch_id()==1
    engine.exchange.close_position.assert_not_awaited()

@pytest.mark.asyncio
async def test_bootstrap_replays_durable_events_before_it_can_be_ready(protected):
    store,engine,r,now,stop=protected
    s,ex=make_service(protected);s.exchange=ex
    s.settings=SimpleNamespace(expected_leverage=5,use_unified_account=False)
    ex.verify_account=AsyncMock(return_value=s.filters);ex.journal_identity=AsyncMock(return_value='classic:test')
    engine.trailing=None
    s.stream.collecting=True;s.stream.ready=False
    engine.submission_allowed=lambda:s.stream.ready
    event={'e':'ORDER_TRADE_UPDATE','o':dict(s='ETHUSDT',c='eg-entry',i=1,S='BUY',x='TRADE',X='FILLED',l='.064',z='.064',L='1691.92',t=101)}
    r.collect_event(event)
    await s._on_reconnect()
    assert not r.events() and not s.stream.ready
    assert len(store.all_fills())==1 and store.active_epoch_id()==1
    ex.close_position.assert_not_awaited()

@pytest.mark.asyncio
async def test_read_batch_admission_does_not_spend_partial_recovery_quota(protected):
    store,engine,r,now,stop=protected
    s,ex=make_service(protected);s.exchange=ex
    client=GridBinanceClient('test','test',use_unified_account=False)
    ex.client=client
    try:
        client.request_budget.used.append((client.request_budget.clock(),1050))
        s._require_read_batch(200)
    except ExchangeReadUnavailable:
        assert sum(w for _,w in client.request_budget.used)==1050
    else:pytest.fail('partial recovery batch consumed budget')
    finally:await client.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('new_fill',[False,True])
async def test_cold_start_event_during_batch_wait_needs_no_filters_and_does_not_exit(protected,new_fill):
    store,engine,r,now,stop=protected
    s,ex=make_service(protected);s.exchange=ex;s.filters=None
    s.stream=SimpleNamespace(ready=False,collecting=True)
    engine.submission_allowed=lambda:s.stream.ready
    store.prepare_order(1,1,'REVERSE','SELL',D('1710.19'),D('.064'),'eg-reverse')
    store.record_order('eg-reverse','2','NEW',D(0))
    ex.open_orders.return_value=[dict(symbol='ETHUSDT',clientOrderId='eg-reverse',orderId=2,status='NEW',executedQty='0')]
    assert r.defer(ExchangeReadUnavailable('recovery_batch_budget'),now_ms=now,stream_ready=True)
    event={'e':'ORDER_TRADE_UPDATE','o':dict(s='ETHUSDT',c='eg-entry',i=1,S='BUY',x='TRADE',X='FILLED',l='.064',z='.064',L='1691.92',t=101)}
    if new_fill:
        store.conn.execute("UPDATE order_intent SET quantity='.080',status='PARTIALLY_FILLED' WHERE client_order_id='eg-entry'")
        event['o'].update(l='.016',z='.080',t=102)
        ex.position.return_value=[dict(symbol='ETHUSDT',positionSide='BOTH',positionAmt='.080')]
    r.collect_event(event)
    s._signal_stale=lambda _:False
    assert await s._on_event(event)
    ex.close_position.assert_not_awaited()
    assert store.active_epoch_id()==1 and store.engine_state()['state']=='PAUSED'
    assert len(store.all_fills())==(2 if new_fill else 1) and not r.events()

@pytest.mark.asyncio
@pytest.mark.parametrize('hazard',['disconnect','lock','foreign'])
async def test_grid_start_rechecks_collector_and_inbox_after_awaited_mark(protected,hazard):
    from strategies.grid.execution.planner import HardLimits
    store,engine,r,now,stop=protected
    collecting=[True];engine.startup_snapshot_allowed=lambda:collecting[0]
    engine.limits=HardLimits(D(240),D(2400),13,5)
    engine.exchange.position=AsyncMock(return_value=[dict(positionSide='BOTH',positionAmt='.064')])
    async def mark():
        if hazard=='disconnect':collecting[0]=False
        if hazard=='lock':store.set_engine_state('LOCKED','collector overflow')
        if hazard=='foreign':r.collect_event({'e':'ORDER_TRADE_UPDATE','o':{'c':'foreign','i':99}})
        return D(1700)
    engine.exchange.mark_price=mark
    with pytest.raises(ExchangeReadUnavailable if hazard=='disconnect' else ValueError):
        await engine._check_start_snapshot([SimpleNamespace(side='SELL',quantity=D('.064'),price=D(1710))])
    engine.exchange.place_limit.assert_not_awaited()

@pytest.mark.asyncio
async def test_grid_start_audits_new_collected_fill_before_resuming_batch(protected):
    from strategies.grid.execution.planner import HardLimits
    store,engine,r,now,stop=protected
    s,ex=make_service(protected)
    engine.limits=HardLimits(D(240),D(2400),13,5)
    engine.startup_snapshot_allowed=lambda:True
    store.conn.execute("UPDATE order_intent SET quantity='.080',status='PARTIALLY_FILLED' WHERE client_order_id='eg-entry'")
    event={'e':'ORDER_TRADE_UPDATE','o':dict(s='ETHUSDT',c='eg-entry',i=1,S='BUY',x='TRADE',X='FILLED',l='.016',z='.080',L='1691.92',t=102)}
    marks=[]
    async def mark():
        if not marks:
            r.collect_event(event)
            ex.position.return_value=[dict(symbol='ETHUSDT',positionSide='BOTH',positionAmt='.080')]
        marks.append(True)
        return D(1700)
    ex.mark_price=mark
    await engine._check_start_snapshot([SimpleNamespace(side='SELL',quantity=D('.080'),price=D(1710))])
    assert len(marks)==2 and len(store.all_fills())==2 and not r.events()
    assert r.get('grid_read_verified')['position']=='0.080'
    assert store.active_epoch_id()==1 and store.active_protections()[0]['exchange_algo_id']=='3'
    ex.close_position.assert_not_awaited()

@pytest.mark.asyncio
async def test_fill_arriving_during_final_grid_audit_repeats_instead_of_raising(protected):
    from strategies.grid.execution.planner import HardLimits
    store,engine,r,now,stop=protected
    s,ex=make_service(protected);engine.limits=HardLimits(D(240),D(2400),13,5)
    engine.startup_snapshot_allowed=lambda:True
    ex.mark_price=AsyncMock(return_value=D(1700))
    store.conn.execute("UPDATE order_intent SET quantity='.080',status='PARTIALLY_FILLED' WHERE client_order_id='eg-entry'")
    ex.open_orders.return_value=[dict(symbol='ETHUSDT',clientOrderId='eg-entry',orderId=1,status='PARTIALLY_FILLED',executedQty='.064')]
    event={'e':'ORDER_TRADE_UPDATE','o':dict(s='ETHUSDT',c='eg-entry',i=1,S='BUY',x='TRADE',X='FILLED',l='.016',z='.080',L='1691.92',t=102)}
    original=engine.reconcile;calls=[]
    async def reconcile():
        result=await original();calls.append(True)
        if len(calls)==1:
            r.collect_event(event)
            ex.open_orders.return_value=[]
            ex.position.return_value=[dict(symbol='ETHUSDT',positionSide='BOTH',positionAmt='.080')]
        return result
    engine.reconcile=reconcile
    assert await engine._finish_start_snapshot()
    assert len(calls)>=3 and len(store.all_fills())==2 and not r.events()
    assert store.engine_state()['state']=='ACTIVE' and store.active_epoch_id()==1
    ex.close_position.assert_not_awaited()


# -------------------------------------------------------------------
# 以下为锁仓逻辑优化（锁仓前宽限）相关新测试
# -------------------------------------------------------------------

# 断流 14s（默认宽限 15s 内）→ PAUSE 不锁
def test_stream_drop_within_grace_pauses_not_locks(protected):
    store, engine, r, now, stop = protected
    # 已有一次 hold（stream.ready 时期），模拟断流后 visibility_lost 被调用
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    # 距断流起始 14000ms → 宽限内
    assert not r.visibility_lost(stream_down_since_ms=now - 14000, now_ms=now)
    assert store.engine_state()["state"] == "PAUSED"


# 断流 16s（超宽限）→ LOCK，谓词 stream_down_beyond_grace
def test_stream_drop_beyond_grace_locks_with_predicate(protected, caplog):
    store, engine, r, now, stop = protected
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    caplog.set_level("ERROR")
    assert r.visibility_lost(stream_down_since_ms=now - 16000, now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"
    locked = [rec for rec in caplog.records
              if rec.levelname == "ERROR" and "stream_down_beyond_grace" in rec.message]
    assert locked, "LOCK 日志应包含 stream_down_beyond_grace"


# 保护证据过期（observed_ms 早于 now-90s）且断流 → LOCK，谓词 evidence_stale
def test_stale_evidence_with_stream_down_locks(protected, caplog):
    store, engine, r, now, stop = protected
    # 先正常 pause 一次建立 hold
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    # 把 evidence observed_ms 改成更早（90001ms 前）
    stale_ev = r.get("grid_read_verified")
    stale_ev["observed_ms"] = now - 90001
    r.put("grid_read_verified", stale_ev)
    caplog.set_level("ERROR")
    assert r.visibility_lost(stream_down_since_ms=now - 5000, now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"
    locked = [rec for rec in caplog.records
              if rec.levelname == "ERROR" and "evidence_stale" in rec.message]
    assert locked


# 风险基线过期（baseline_verified 记录年龄 > 90s）且断流 → LOCK，谓词 risk_baseline_stale
def test_stale_risk_baseline_with_stream_down_locks(protected, caplog):
    store, engine, r, now, stop = protected
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    # 把 equity_checkpoint 的 created_at_ms 改到 90001ms 前
    store.conn.execute("UPDATE equity_checkpoint SET created_at_ms=?", (now - 90001,))
    caplog.set_level("ERROR")
    assert r.visibility_lost(stream_down_since_ms=now - 5000, now_ms=now)
    assert store.engine_state()["state"] == "LOCKED"
    locked = [rec for rec in caplog.records
              if rec.levelname == "ERROR" and "risk_baseline_stale" in rec.message]
    assert locked


# stream.ready=True 的 REST 读失败回归：
#   - 首次 hold 前证据/风险新鲜 → PAUSE（新语义与旧行为一致）
#   - 已有 hold 后证据过期仍返回 True（保持旧行为不 LOCK）
def test_stream_ready_rest_unavailable_regression(protected):
    store, engine, r, now, stop = protected
    # 场景 1：首次 hold 前，证据新鲜 + 风险新鲜 + stream.ready=True → PAUSE
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now, stream_ready=True)
    assert store.engine_state()["state"] == "PAUSED"
    assert r.active()
    # 场景 2：已有 hold 后，让证据过期 + 风险过期 + stream.ready=True → 仍返回 True（旧行为）
    stale_ev = r.get("grid_read_verified")
    stale_ev["observed_ms"] = now - 90001
    r.put("grid_read_verified", stale_ev)
    store.conn.execute("UPDATE equity_checkpoint SET created_at_ms=?", (now - 90001,))
    # 已有 hold 时 stream_ready=True 的 defer 不应锁仓
    assert r.defer(ExchangeReadUnavailable("quota"), now_ms=now + 1000, stream_ready=True)
    assert store.engine_state()["state"] == "PAUSED"


# read_stream_grace_ms：默认 15000；非法值抛 ValueError
from strategies.grid.execution.read_recovery import read_stream_grace_ms


def test_read_stream_grace_ms_default_and_validation():
    # 默认环境变量 → 15000ms
    assert read_stream_grace_ms({}) == 15000
    # 覆盖合法值
    assert read_stream_grace_ms({"GRID_READ_STREAM_GRACE_SECONDS": "30"}) == 30000
    # 非法值
    for bad in ("-1", "0", "nan", "inf", "abc"):
        with pytest.raises(ValueError):
            read_stream_grace_ms({"GRID_READ_STREAM_GRACE_SECONDS": bad})


# UserStream._unavailable 置 down_since_ms；ready=True 时清零
def test_user_stream_down_since_ms_semantics():
    from strategies.grid.execution.stream import UserStream

    stream = UserStream(
        AsyncMock(), "testnet",
        on_event=AsyncMock(), on_reconnect=AsyncMock(),
        on_disconnect=AsyncMock(), on_idle=AsyncMock(),
        testnet_base="wss://invalid", pm=True,
    )
    assert stream.down_since_ms is None
    before = int(time.time() * 1000) - 100  # 允许时钟抖动
    stream._unavailable()
    assert stream.down_since_ms is not None
    assert stream.down_since_ms >= before and stream.down_since_ms <= int(time.time() * 1000) + 100
    # 再次 unavailable 不覆盖（保持首次断流时间）
    first = stream.down_since_ms
    stream._unavailable()
    assert stream.down_since_ms == first


# LOCK 日志必须包含 kind/api_code/endpoint/http_status 字段与命中谓词
def test_lock_log_contains_required_fields(protected, caplog):
    store, engine, r, now, stop = protected
    store.conn.execute("UPDATE protection SET status='CANCELED'")
    caplog.set_level("ERROR")
    err = ExchangeReadUnavailable("quota", api_code=-1003, endpoint="/fapi/v1/openOrders",
                                  http_status=418)
    r.defer(err, now_ms=now, stream_ready=False, stream_down_since_ms=now)
    assert store.engine_state()["state"] == "LOCKED"
    errors = [rec.message for rec in caplog.records if rec.levelname == "ERROR"]
    assert errors, "应产生 ERROR 级 LOCK 日志"
    msg = errors[-1]
    for token in ("protection_not_verified", "kind=quota", "-1003",
                  "/fapi/v1/openOrders", "http_status=418"):
        assert token in msg, f"LOCK 日志缺字段 {token!r}"
