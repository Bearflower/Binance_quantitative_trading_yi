"""网格自动新风险周期解锁（schema v6 risk_cycle）回归测试。

覆盖四条主线：
1. 迁移：全新库 v6 结构、v5→v6 历史保真、幂等、错误版本拒绝。
2. store.unlock_risk_cycle：成功固化与审计、拒绝矩阵、失败回滚。
3. main 自动解锁：_is_auto_unlock_lock / _waiting_for_operator 判定矩阵、
   成功闭环（解锁+通知+清缓存）、拒绝短路矩阵、读恢复 drain、节流、技术锁不二次解锁。
4. 重启：解锁后新 DecisionStore / RiskTracker 仍识别当前周期且旧信号被 cutoff 挡住。
"""

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from strategies.grid.execution.contracts import ExecutionSettings
from strategies.grid.execution.main import ExecutorService
from strategies.grid.execution.position_recovery import (
    PositionLockRecovery, RecoveryEvidenceError, UnownedRecoveryActivity)
from strategies.grid.execution.read_recovery import ExchangeReadUnavailable
from strategies.grid.execution.risk import (
    RiskAssessment, RiskLimits, RiskStatus, beijing_day)
from strategies.grid.execution.risk_tracker import RiskTracker
from strategies.grid.execution.store import (
    SCHEMA_VERSION, SIGNAL_CUTOFF_KEYS, DecisionStore, migrate)
from test_risk_tracker import FakeRiskExchange

DRAWDOWN_LOCK = "risk: drawdown_usdt"
MIXED_DAILY_LOCK = "risk: daily_usdt,drawdown_usdt"
# 用户事故库中的历史峰值冻结值，v5 迁移保真断言以此为准。
V5_PEAK = "303.35221400"
V5_CURSOR = "grid-v5seed"
V5_LOCK_AT = 1_700_000_000_000


# ---------------------------------------------------------------------------
# 构造 helper
# ---------------------------------------------------------------------------

def _v5_payload(ts=1000):
    kline = max(0, ts - 1)
    return {"symbol": "ETHUSDT", "state": "OSCILLATION", "calculated_at_ms": ts,
            "last_closed_kline_ms": {"15m": kline, "1h": kline, "4h": kline}}


def build_v5_library(path: Path, *, locked_reason=None) -> None:
    """手工构造 v5 结构历史库：一条已 ack 决策 + 历史峰值 checkpoint。

    equity_checkpoint 刻意不带 cycle_id 列（v5 原始形态），其余表交给 migrate 补齐。
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript("""
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE decisions (
                decision_id TEXT PRIMARY KEY,
                calculated_at_ms INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL
            );
            CREATE TABLE execution_cursor (
                id INTEGER PRIMARY KEY CHECK(id=1),
                decision_id TEXT REFERENCES decisions(decision_id)
            );
            CREATE TABLE engine_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                state TEXT NOT NULL,
                lock_reason TEXT,
                updated_at_ms INTEGER NOT NULL
            );
            CREATE TABLE equity_checkpoint (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day_beijing TEXT NOT NULL,
                baseline_equity TEXT NOT NULL,
                baseline_verified INTEGER NOT NULL,
                equity TEXT NOT NULL,
                peak_equity TEXT NOT NULL,
                transfer_fingerprint TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL
            );
        """)
        conn.execute("INSERT INTO schema_meta VALUES('version','5')")
        conn.execute("INSERT INTO decisions VALUES(?, 1000, ?, 'hash', 1000)",
                     (V5_CURSOR, json.dumps(_v5_payload(), sort_keys=True,
                                            separators=(",", ":"))))
        conn.execute("INSERT INTO execution_cursor VALUES(1, ?)", (V5_CURSOR,))
        conn.execute("INSERT INTO engine_state VALUES(1, ?, ?, ?)",
                     ("LOCKED" if locked_reason else "FLAT", locked_reason,
                      V5_LOCK_AT))
        conn.execute("""INSERT INTO equity_checkpoint(day_beijing,baseline_equity,
            baseline_verified,equity,peak_equity,transfer_fingerprint,created_at_ms)
            VALUES('2026-12-29','300','1','280',?,'none',1767000000000)""", (V5_PEAK,))
        conn.commit()
    finally:
        conn.close()


def _publish(store, ts, *, state="OSCILLATION", executable=True, feasible=True):
    """发布一条业务决策；executable/feasibility 由 unlock 与 grid_signal_usable 消费。"""
    payload = {"symbol": "ETHUSDT", "state": state, "calculated_at_ms": ts,
               "executable": executable, "feasibility": {"feasible": feasible},
               "last_closed_kline_ms": {"15m": ts - 60_000, "1h": ts - 120_000,
                                        "4h": ts - 300_000}}
    return store.publish(payload, "test-hash")


def build_locked_store(path: Path, *, locked_reason=DRAWDOWN_LOCK,
                       publish_trigger=True, create_epoch=True,
                       publish_stale=False):
    """真实锁定场景：旧决策已 ack →（可选锁前旧信号）→ epoch 已 CLOSED →
    引擎纯回撤 LOCKED → 锁后新鲜触发信号。

    publish 受发布时间单调约束，所有决策按时间升序发布。
    返回 (store, ctx)；ctx 含 lock_at_ms / trigger_id / trigger_ts / old_id /
    stale_id / epoch_id。
    """
    migrate(path)
    store = DecisionStore(path)
    store.bind_account("pm")
    old_id = _publish(store, 1_000_000)
    store.acknowledge(old_id)
    stale_id = None
    if publish_stale:
        # 时间必须晚于已发布最大值且早于锁；先占位，实际 ts 待锁定后回填不可行，
        # 因此用"锁定前最后一条旧信号"的确定时刻（锁定发生在同毫秒级，取 old+1ms）。
        stale_id = _publish(store, 1_000_001)
    epoch_id = store.create_epoch(old_id) if create_epoch else None
    if epoch_id is not None:
        store.close_epoch(epoch_id)
    store.set_engine_state("LOCKED", locked_reason)
    ctx = {"lock_at_ms": store.engine_state()["updated_at_ms"],
           "old_id": old_id, "stale_id": stale_id,
           "epoch_id": epoch_id, "trigger_id": None, "trigger_ts": None}
    if publish_trigger:
        ctx["trigger_ts"] = ctx["lock_at_ms"] + 60_000
        ctx["trigger_id"] = _publish(store, ctx["trigger_ts"])
    return store, ctx


def _risk_assessment(*, status=RiskStatus.EXIT_LOCKED, reasons=("drawdown_usdt",),
                     daily_loss=Decimal("2"), drawdown=Decimal("3.35221400"),
                     equity=Decimal("300"), peak=Decimal(V5_PEAK),
                     baseline=Decimal("300")):
    return RiskAssessment(status=status, reasons=reasons, daily_loss_usdt=daily_loss,
                          drawdown_usdt=drawdown, next_peak_equity_usdt=peak,
                          equity_usdt=equity, peak_equity_usdt=peak,
                          baseline_equity_usdt=baseline)


def build_auto_unlock_service(store, *, flag=True, stream_ready=True,
                              read_active=False, events=(), verify_flat=None,
                              verify_identity="pm", replay=None):
    """按 test_main.py 的既有风格用 __new__ 装配最小 ExecutorService 依赖。"""
    service = ExecutorService.__new__(ExecutorService)
    service.store = store
    service.auto_unlock_risk_cycle = flag
    service._unlock_throttle_until = 0.0
    service.stream = SimpleNamespace(ready=stream_ready)
    service.read_recovery = SimpleNamespace(
        active=lambda: read_active, events=lambda: list(events))
    service.risk_tracker = SimpleNamespace(
        limits=SimpleNamespace(max_daily_loss_usdt=Decimal("15")))
    if verify_flat is None:
        verify_flat_mock = AsyncMock(return_value=None)
    else:
        verify_flat_mock = AsyncMock(side_effect=verify_flat)
    if isinstance(verify_identity, Exception):
        identity_mock = AsyncMock(side_effect=verify_identity)
    else:
        identity_mock = AsyncMock(return_value=verify_identity)
    service.position_recovery = SimpleNamespace(
        _verify_flat=verify_flat_mock, verify_identity=identity_mock)
    service.alert_sender = AsyncMock(return_value=True)
    service._replay_read_events = (AsyncMock(return_value=True)
                                   if replay is None else replay)
    service._risk_result = "stale"
    service._last_risk_ms = 123
    return service


def assert_still_locked(store, ctx):
    """解锁失败后的回滚完整性断言：仍 LOCKED、无周期、无审计、无 cutoff、cursor 未动。"""
    state = store.engine_state()
    assert state["state"] == "LOCKED"
    assert state["lock_reason"] == DRAWDOWN_LOCK
    assert state["updated_at_ms"] == ctx["lock_at_ms"]
    assert store.current_risk_cycle() is None
    row = store.conn.execute("SELECT COUNT(*) FROM schema_meta WHERE key LIKE "
                             "'grid_risk_cycle_unlock:%'").fetchone()
    assert row[0] == 0
    assert store.conn.execute("SELECT 1 FROM schema_meta WHERE key="
                              "'risk_cycle_unlock_cutoff_ms'").fetchone() is None
    assert store.cursor() == ctx["old_id"]


def _unlock_kwargs(ctx, **overrides):
    # now_ms 必传：与触发信号 calculated_at_ms 对齐，保证 store 内新鲜度复核通过。
    # 触发信号 calculated_at_ms=trigger_ts；grid_signal_usable 要求 0<=now-calc<=90min，
    # grid_candles_current 要求 15m/1h/4h 未过期，故取 trigger_ts + 60s 窗口内。
    now_ms = overrides.pop("now_ms", None)
    if now_ms is None:
        now_ms = (ctx["trigger_ts"] + 60_000) if ctx.get("trigger_ts") else int(time.time() * 1000)
    kwargs = dict(
        lock_at_ms=ctx["lock_at_ms"], lock_reason=DRAWDOWN_LOCK,
        new_peak_equity=Decimal("300"), prev_peak_equity=Decimal(V5_PEAK),
        prev_drawdown_usdt=Decimal("3.35221400"), daily_loss_usdt=Decimal("2"),
        trigger_decision_id=ctx["trigger_id"],
        trigger_calculated_at_ms=ctx["trigger_ts"],
        audit_summary="audit-ok", recovered_at_ms=ctx["lock_at_ms"] + 120_000,
        now_ms=now_ms,
        expected_journal_digest=None)
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# 1. 迁移
# ---------------------------------------------------------------------------

def test_fresh_migration_creates_v6_structure(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    migrate(path)
    conn = sqlite3.connect(str(path))
    try:
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
        assert version == str(SCHEMA_VERSION) == "6"
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(equity_checkpoint)").fetchall()}
        assert "cycle_id" in columns
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "risk_cycle" in tables
        assert conn.execute("SELECT COUNT(*) FROM risk_cycle").fetchone()[0] == 0
    finally:
        conn.close()
    store = DecisionStore(path)
    assert store.current_risk_cycle() is None
    assert store.signal_cutoff_ms() == 0
    store.close()


def test_v5_migration_preserves_history_and_adds_cycle_columns(tmp_path):
    path = tmp_path / "v5.sqlite3"
    build_v5_library(path, locked_reason=DRAWDOWN_LOCK)
    migrate(path)
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "6"
        # 旧行 cycle_id 保持 NULL（继承周期），峰值/权益/指纹逐列保真。
        checkpoint = conn.execute(
            "SELECT peak_equity,equity,baseline_equity,baseline_verified,"
            "transfer_fingerprint,cycle_id FROM equity_checkpoint").fetchone()
        assert checkpoint == (V5_PEAK, "280", "300", 1, "none", None)
        assert conn.execute("SELECT COUNT(*) FROM risk_cycle").fetchone()[0] == 0
        # engine_state 保持锁定事实，cursor/decisions 不变。
        assert conn.execute(
            "SELECT state,lock_reason,updated_at_ms FROM engine_state WHERE id=1"
        ).fetchone() == ("LOCKED", DRAWDOWN_LOCK, V5_LOCK_AT)
        assert conn.execute(
            "SELECT decision_id FROM execution_cursor WHERE id=1"
        ).fetchone()[0] == V5_CURSOR
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1
    finally:
        conn.close()
    store = DecisionStore(path)
    assert store.latest_decision()["decision_id"] == V5_CURSOR
    assert store.current_risk_cycle() is None
    store.close()


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "idempotent.sqlite3"
    build_v5_library(path, locked_reason=DRAWDOWN_LOCK)
    for _ in range(3):
        migrate(path)
    conn = sqlite3.connect(str(path))
    try:
        # cycle_id 列只出现一次，历史数据与锁定状态在重复迁移后仍不变。
        cycle_columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(equity_checkpoint)").fetchall()]
        assert cycle_columns.count("cycle_id") == 1
        assert conn.execute(
            "SELECT peak_equity,cycle_id FROM equity_checkpoint"
        ).fetchone() == (V5_PEAK, None)
        assert conn.execute(
            "SELECT state,lock_reason FROM engine_state WHERE id=1"
        ).fetchone() == ("LOCKED", DRAWDOWN_LOCK)
        assert conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "6"
    finally:
        conn.close()


def test_migration_rejects_unknown_version(tmp_path):
    path = tmp_path / "future.sqlite3"
    migrate(path)
    conn = sqlite3.connect(str(path))
    conn.execute("UPDATE schema_meta SET value='999' WHERE key='version'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="execution schema version mismatch"):
        migrate(path)


# ---------------------------------------------------------------------------
# 2. store.unlock_risk_cycle
# ---------------------------------------------------------------------------

def test_unlock_risk_cycle_success_archives_cycle_and_flushes_state(tmp_path):
    store, ctx = build_locked_store(tmp_path / "unlock.sqlite3")
    digest = store.recovery_journal_digest()
    recovered_at = ctx["lock_at_ms"] + 120_000
    cycle_id = store.unlock_risk_cycle(**_unlock_kwargs(
        ctx, expected_journal_digest=digest, recovered_at_ms=recovered_at))
    assert cycle_id == 1
    cycle = store.current_risk_cycle()
    assert cycle["id"] == 1
    assert cycle["opened_at_ms"] == recovered_at == cycle["created_at_ms"]
    assert cycle["initial_peak_equity"] == "300"
    assert cycle["prev_peak_equity"] == V5_PEAK
    assert cycle["prev_drawdown_usdt"] == "3.35221400"
    assert cycle["prev_lock_reason"] == DRAWDOWN_LOCK
    assert cycle["trigger_decision_id"] == ctx["trigger_id"]
    assert cycle["trigger_calculated_at_ms"] == ctx["trigger_ts"]
    assert cycle["audit_summary"] == "audit-ok"
    state = store.engine_state()
    assert state["state"] == "FLAT" and state["lock_reason"] is None
    assert state["updated_at_ms"] == recovered_at
    # cutoff 屏障 = max(lock_at_ms, trigger_ts - 1, 0)，严格小于触发信号时间。
    assert store.signal_cutoff_ms() == ctx["trigger_ts"] - 1
    audit = json.loads(store.conn.execute(
        "SELECT value FROM schema_meta WHERE key='grid_risk_cycle_unlock:1'"
    ).fetchone()[0])
    assert audit["cycle_id"] == audit["new_cycle_id"] == 1
    assert audit["prev_peak_equity"] == V5_PEAK
    assert audit["prev_drawdown_usdt"] == "3.35221400"
    assert audit["daily_loss_usdt"] == "2"
    assert audit["lock_reason"] == DRAWDOWN_LOCK
    assert audit["trigger_decision_id"] == ctx["trigger_id"]
    assert audit["lock_at_ms"] == ctx["lock_at_ms"]
    assert audit["recovered_at_ms"] == recovered_at
    assert audit["cutoff"] == ctx["trigger_ts"] - 1
    assert audit["journal_digest"] == digest
    store.close()


def test_unlock_filters_stale_signals_and_admits_newer_ones(tmp_path):
    path = tmp_path / "filter.sqlite3"
    store, ctx = build_locked_store(path, publish_stale=True)
    store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    # 锁前旧信号（rowid 在 cursor 之后、时间早于锁）只能靠 cutoff 屏障过滤。
    pending = store.pending_decisions()
    assert [row["decision_id"] for row in pending] == [ctx["trigger_id"]]
    # 触发信号之后发布的新决策不被屏障挡住。
    next_id = _publish(store, ctx["trigger_ts"] + 60_000)
    pending = store.pending_decisions()
    assert [row["decision_id"] for row in pending] == [ctx["trigger_id"], next_id]
    store.close()


def test_unlock_rejects_state_or_reason_mismatch(tmp_path):
    # 1) 引擎未锁定。
    path = tmp_path / "flat.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    trigger_id = _publish(store, int(time.time() * 1000) + 60_000)
    ctx = {"lock_at_ms": 1, "old_id": None, "stale_id": None,
           "epoch_id": None, "trigger_id": trigger_id,
           "trigger_ts": int(time.time() * 1000) + 60_000}
    with pytest.raises(RuntimeError, match="engine state"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    assert store.engine_state()["state"] == "FLAT"
    store.close()
    # 2) lock_reason 与入参不一致。
    store, ctx = build_locked_store(tmp_path / "reason.sqlite3")
    with pytest.raises(RuntimeError, match="engine state"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx, lock_reason="risk: daily_usdt"))
    assert_still_locked(store, ctx)
    store.close()
    # 3) 真实锁是 daily+drawdown 混合原因，不能用纯 drawdown 入参解锁。
    store, ctx = build_locked_store(tmp_path / "mixed.sqlite3",
                                    locked_reason=MIXED_DAILY_LOCK)
    with pytest.raises(RuntimeError, match="engine state"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    assert store.engine_state()["lock_reason"] == MIXED_DAILY_LOCK
    assert store.current_risk_cycle() is None
    store.close()
    # 4) updated_at_ms 漂移（与锁定时刻不一致）。
    store, ctx = build_locked_store(tmp_path / "drift.sqlite3")
    with pytest.raises(RuntimeError, match="engine state"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx,
                                                 lock_at_ms=ctx["lock_at_ms"] - 1))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_rejects_unsettled_account(tmp_path):
    store, ctx = build_locked_store(tmp_path / "unsettled.sqlite3")
    # active epoch 未关闭。
    active_epoch = store.create_epoch(ctx["trigger_id"])
    with pytest.raises(RuntimeError, match="account is not flat"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.close_epoch(active_epoch)
    # active 挂单。
    store.prepare_order(ctx["epoch_id"], 0, "ENTRY", "BUY",
                        Decimal("2000"), Decimal("0.01"), "eg-unlock-test")
    with pytest.raises(RuntimeError, match="account is not flat"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.conn.execute("DELETE FROM order_intent WHERE client_order_id='eg-unlock-test'")
    # active 保护单。
    store.conn.execute(
        "INSERT INTO protection(client_algo_id,epoch_id,side,trigger_price,status,"
        "exchange_algo_id) VALUES('algo-unlock',?, 'SELL','2100','NEW',NULL)",
        (ctx["epoch_id"],))
    with pytest.raises(RuntimeError, match="account is not flat"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.conn.execute("DELETE FROM protection WHERE client_algo_id='algo-unlock'")
    # 同样的证据下再解锁应成功，证明前三次失败均未产生部分写入。
    store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    assert store.engine_state()["state"] == "FLAT"
    store.close()


def test_unlock_rejects_missing_or_closed_epoch(tmp_path):
    path = tmp_path / "no-epoch.sqlite3"
    store, ctx = build_locked_store(path, create_epoch=False)
    with pytest.raises(RuntimeError, match="account is not flat"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_rejects_bad_trigger_signal(tmp_path):
    variants = [
        ("missing", dict(trigger_decision_id="grid-missing")),
        ("older_than_cursor", dict(_use_old=True)),
        ("not_after_lock", dict(trigger_calculated_at_ms=None)),
        ("not_after_cutoff", dict(_write_cutoff=True)),
        ("exit_state", dict(_republish=dict(state="NORMAL_STRONG_TREND"))),
        ("not_executable", dict(_republish=dict(executable=False))),
        ("not_feasible", dict(_republish=dict(feasible=False))),
    ]
    for index, (name, overrides) in enumerate(variants):
        path = tmp_path / f"trigger-{index}.sqlite3"
        republish = overrides.pop("_republish", None)
        write_cutoff = overrides.pop("_write_cutoff", False)
        use_old = overrides.pop("_use_old", False)
        store, ctx = build_locked_store(path)
        if republish is not None:
            later_ts = ctx["trigger_ts"] + 60_000
            later_id = _publish(store, later_ts, **republish)
            overrides.setdefault("trigger_decision_id", later_id)
            overrides.setdefault("trigger_calculated_at_ms", later_ts)
        if use_old:
            overrides["trigger_decision_id"] = ctx["old_id"]
        if name == "not_after_lock":
            overrides["trigger_calculated_at_ms"] = ctx["lock_at_ms"]
        if write_cutoff:
            store.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) VALUES"
                "('stop_signal_cutoff_ms',?)", (str(ctx["trigger_ts"] + 1000),))
        with pytest.raises(RuntimeError):
            store.unlock_risk_cycle(**_unlock_kwargs(ctx, **overrides))
        assert_still_locked(store, ctx)
        store.close()


def test_unlock_rejects_bad_amounts_times_and_digest(tmp_path):
    variants = [
        ("zero_peak", dict(new_peak_equity=Decimal("0")), ValueError),
        ("nan_peak", dict(new_peak_equity=Decimal("NaN")), ValueError),
        ("none_prev_peak", dict(prev_peak_equity=None), ValueError),
        ("negative_drawdown", dict(prev_drawdown_usdt=Decimal("-1")), ValueError),
        ("negative_daily", dict(daily_loss_usdt=Decimal("-0.01")), ValueError),
        ("recovered_not_after_lock", dict(recovered_at_ms=None), ValueError),
        ("digest_changed", dict(expected_journal_digest="0" * 64), RuntimeError),
    ]
    for index, (name, overrides, error) in enumerate(variants):
        path = tmp_path / f"amount-{index}.sqlite3"
        store, ctx = build_locked_store(path)
        if name == "recovered_not_after_lock":
            overrides["recovered_at_ms"] = ctx["lock_at_ms"]
        with pytest.raises(error):
            store.unlock_risk_cycle(**_unlock_kwargs(ctx, **overrides))
        assert_still_locked(store, ctx)
        store.close()


def test_unlock_rejects_stale_signal_at_commit_now_ms(tmp_path):
    """校验 9 负向直测：now_ms 超出信号 90min 新鲜度上限 → grid_signal_usable 失败。

    触发信号 calculated_at_ms=trigger_ts；取 now_ms=trigger_ts+91min 使
    now-calculated>90min。断言 raises RuntimeError（no longer fresh or tradable），
    且 rollback 后无部分写入（仍 LOCKED、无周期/审计/cutoff、cursor 未动）。
    """
    store, ctx = build_locked_store(tmp_path / "stale-signal.sqlite3")
    over_ms = ctx["trigger_ts"] + 91 * 60_000
    with pytest.raises(RuntimeError, match="no longer fresh or tradable"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=over_ms))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_rejects_stale_candles_at_commit_now_ms(tmp_path):
    """校验 9 负向直测：信号仍新鲜但 15m K 线超龄 → grid_candles_current 失败。

    取 now_ms=trigger_ts+30min：now-last_closed_kline_ms["15m"]=31min>30min 上限，
    而 now-calculated_at_ms=30min<=90min（信号仍新鲜）。断言 raises RuntimeError
    （klines are no longer current）且无部分写入。
    """
    store, ctx = build_locked_store(tmp_path / "stale-candles.sqlite3")
    over_ms = ctx["trigger_ts"] + 30 * 60_000
    with pytest.raises(RuntimeError, match="klines are no longer current"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=over_ms))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_rejects_clock_rollback_now_ms(tmp_path):
    """校验 9 负向直测：now_ms 早于 calculated_at_ms（时钟回退）→ usable 失败。

    grid_signal_usable 要求 0<=now_ms-calculated_at_ms；now_ms=trigger_ts-1 时
    差值为负。断言 raises RuntimeError 且无部分写入。
    """
    store, ctx = build_locked_store(tmp_path / "rollback.sqlite3")
    early_ms = ctx["trigger_ts"] - 1
    with pytest.raises(RuntimeError, match="no longer fresh or tradable"):
        store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=early_ms))
    assert_still_locked(store, ctx)
    store.close()


def test_set_engine_state_lock_protection_still_blocks_flat(tmp_path):
    store, ctx = build_locked_store(tmp_path / "guard.sqlite3")
    with pytest.raises(RuntimeError, match="operator unlock"):
        store.set_engine_state("FLAT")
    assert store.engine_state()["state"] == "LOCKED"
    # 原语是唯一绕过路径：成功解锁后普通路径恢复可用（FLAT→LOCKED 合法）。
    store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.set_engine_state("LOCKED", "operator review")
    assert store.engine_state()["state"] == "LOCKED"
    store.close()


# ---------------------------------------------------------------------------
# 3. main 自动解锁
# ---------------------------------------------------------------------------

def build_real_executor(tmp_path, extra_env=None):
    """完整构造 ExecutorService（轻量依赖），覆盖 __init__ 的 flag 解析分支。"""
    path = tmp_path / "executor.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    env = {"GRID_EXECUTION_HEARTBEAT": str(tmp_path / "heartbeat.json")}
    env.update(extra_env or {})
    service = ExecutorService(ExecutionSettings(
        max_daily_loss_usdt=Decimal("15"), max_drawdown_usdt=Decimal("20"),
        max_open_orders=5, expected_leverage=5), store, SimpleNamespace(), env)
    return service, store


@pytest.mark.parametrize("raw,expected", [
    (None, True),
    ("true", True),
    ("TRUE", True),
    ("false", False),
    (" false ", False),
])
def test_executor_auto_unlock_flag_parsing(tmp_path, raw, expected):
    extra = {} if raw is None else {"GRID_AUTO_UNLOCK_RISK_CYCLE": raw}
    service, store = build_real_executor(tmp_path, extra)
    assert service.auto_unlock_risk_cycle is expected
    assert service._unlock_throttle_until == 0.0
    store.close()


@pytest.mark.parametrize("raw", ["yes", "0", ""])
def test_executor_auto_unlock_flag_rejects_invalid_value(tmp_path, raw):
    with pytest.raises(ValueError, match="GRID_AUTO_UNLOCK_RISK_CYCLE"):
        build_real_executor(tmp_path, {"GRID_AUTO_UNLOCK_RISK_CYCLE": raw})


def test_is_auto_unlock_lock_matches_pure_drawdown_with_origin(tmp_path):
    store, ctx = build_locked_store(tmp_path / "match.sqlite3")
    state = store.engine_state()
    service = build_auto_unlock_service(store)
    assert service._is_auto_unlock_lock(state) is True
    # flag 关闭 → kill switch 生效。
    assert build_auto_unlock_service(
        store, flag=False)._is_auto_unlock_lock(state) is False
    # 其他锁 reason 一律不匹配。
    for reason in ("risk: daily_usdt", "risk: account_transfer",
                   "risk: equity_or_income_evidence_unavailable",
                   "foreign order", "exchange reconciliation failed",
                   MIXED_DAILY_LOCK):
        assert service._is_auto_unlock_lock(
            {**state, "lock_reason": reason}) is False, reason
    # 非 LOCKED 状态不匹配。
    assert service._is_auto_unlock_lock({**state, "state": "FLAT"}) is False
    # origin 缺失 → fail-closed。
    store.conn.execute("DELETE FROM schema_meta WHERE key='grid_lock_origin'")
    assert service._is_auto_unlock_lock(state) is False
    store.close()


def test_is_auto_unlock_lock_rejects_foreign_origin(tmp_path):
    store, _ = build_locked_store(tmp_path / "origin.sqlite3")
    state = store.engine_state()
    service = build_auto_unlock_service(store)
    store.conn.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)",
                       ("grid_lock_origin", json.dumps(
                           dict(reason="risk: daily_usdt", at_ms=1, epoch_id=None))))
    assert service._is_auto_unlock_lock(state) is False
    store.close()


def test_is_auto_unlock_lock_fails_closed_without_origin_getter():
    state = {"state": "LOCKED", "lock_reason": DRAWDOWN_LOCK, "updated_at_ms": 1}
    service = build_auto_unlock_service(SimpleNamespace())
    assert service._is_auto_unlock_lock(state) is False


def test_waiting_for_operator_releases_pure_drawdown_lock(tmp_path):
    store, _ = build_locked_store(tmp_path / "waiting.sqlite3")
    service = build_auto_unlock_service(store)
    service.position_recovery = PositionLockRecovery(store, None)
    assert service._waiting_for_operator() is False
    # flag 关闭时同一把锁回到等待人工的行为。
    flag_off = build_auto_unlock_service(store, flag=False)
    flag_off.position_recovery = PositionLockRecovery(store, None)
    assert flag_off._waiting_for_operator() is True
    store.close()
    # 其他风险锁保持等待行为；可恢复技术锁则走技术恢复路径（同样不等待人工）。
    store2, _ = build_locked_store(tmp_path / "waiting-daily.sqlite3",
                                   locked_reason="risk: daily_usdt")
    service2 = build_auto_unlock_service(store2)
    service2.position_recovery = PositionLockRecovery(store2, None)
    assert service2._waiting_for_operator() is True
    store3, _ = build_locked_store(tmp_path / "waiting-tech.sqlite3",
                                   locked_reason="exchange reconciliation failed")
    service3 = build_auto_unlock_service(store3)
    service3.position_recovery = PositionLockRecovery(store3, None)
    assert service3.position_recovery.can_recover(
        store3.engine_state()) is True
    assert service3._waiting_for_operator() is False
    store2.close()
    store3.close()


async def test_auto_unlock_success_flow(tmp_path):
    store, ctx = build_locked_store(tmp_path / "success.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000
    # 提交时刻与对账时刻一致：生产语义下 fresh_now_ms≈now_ms，保证最终复核通过。
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "FLAT"
    assert store.current_risk_cycle()["id"] == 1
    assert service._risk_result is None
    assert service._last_risk_ms == 0
    service.alert_sender.assert_awaited_once()
    message = service.alert_sender.await_args.args[0]
    assert "风险周期自动解锁" in message
    assert ctx["trigger_id"] in message
    service.position_recovery._verify_flat.assert_awaited_once_with(
        store.latest_epoch(), now_ms)
    service.position_recovery.verify_identity.assert_awaited_once()
    # 解锁后 pending 只含触发信号，可直接被下一 tick 处理。
    assert [row["decision_id"] for row in store.pending_decisions()] == \
        [ctx["trigger_id"]]
    store.close()


async def test_auto_unlock_rejection_matrix_keeps_locked(tmp_path):
    scenarios = [
        ("no_latest_decision", dict(_drop_trigger=True)),
        ("decision_older_than_lock", dict(_drop_trigger=True,
                                          _republish_before_lock=True)),
        ("decision_older_than_cutoff", dict(_raise_cutoff=True)),
        ("stale_signal_beyond_90min", dict(now_offset=91 * 60_000)),
        ("candles_not_current", dict(now_offset=89 * 60_000)),
        ("latest_signal_is_exit", dict(_republish_exit=True)),
        ("stream_not_ready", dict(stream_ready=False)),
        ("read_recovery_active", dict(read_active=True)),
        ("drain_failed", dict(events=("e1",), replay_result=False)),
        ("risk_not_exit_locked", dict(risk=RiskAssessment(
            status=RiskStatus.ALLOW, reasons=()))),
        ("reasons_contain_daily", dict(risk=RiskAssessment(
            status=RiskStatus.EXIT_LOCKED,
            reasons=("daily_usdt", "drawdown_usdt"),
            daily_loss_usdt=Decimal("15"), drawdown_usdt=Decimal("3.35221400"),
            equity_usdt=Decimal("300"), peak_equity_usdt=Decimal(V5_PEAK),
            baseline_equity_usdt=Decimal("300")))),
        ("daily_loss_at_limit", dict(risk=RiskAssessment(
            status=RiskStatus.EXIT_LOCKED, reasons=("daily_usdt",),
            daily_loss_usdt=Decimal("15"), drawdown_usdt=Decimal("3.35221400"),
            equity_usdt=Decimal("300"), peak_equity_usdt=Decimal(V5_PEAK),
            baseline_equity_usdt=Decimal("300")))),
        ("missing_equity_evidence", dict(risk=RiskAssessment(
            status=RiskStatus.EXIT_LOCKED, reasons=("drawdown_usdt",),
            daily_loss_usdt=Decimal("2"), drawdown_usdt=Decimal("3.35221400"),
            equity_usdt=None, peak_equity_usdt=Decimal(V5_PEAK)))),
        ("verify_flat_failed", dict(verify_flat=RecoveryEvidenceError(
            "exchange net position is not flat"))),
        ("identity_mismatch", dict(verify_identity=UnownedRecoveryActivity(
            "account identity differs during grid recovery"))),
        ("latest_epoch_not_closed", dict(_open_epoch=True)),
    ]
    for index, (name, kwargs) in enumerate(scenarios):
        path = tmp_path / f"reject-{index}.sqlite3"
        store, ctx = build_locked_store(path)
        drop_trigger = kwargs.pop("_drop_trigger", False)
        republish_before_lock = kwargs.pop("_republish_before_lock", False)
        raise_cutoff = kwargs.pop("_raise_cutoff", False)
        republish_exit = kwargs.pop("_republish_exit", False)
        open_epoch = kwargs.pop("_open_epoch", False)
        now_offset = kwargs.pop("now_offset", 60_000)
        replay_result = kwargs.pop("replay_result", None)
        risk = kwargs.pop("risk", None) or _risk_assessment()
        if drop_trigger:
            store.conn.execute("DELETE FROM decisions WHERE decision_id=?",
                               (ctx["trigger_id"],))
        if republish_before_lock:
            _publish(store, ctx["lock_at_ms"] - 30_000)
        if raise_cutoff:
            store.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) VALUES"
                "('stop_signal_cutoff_ms',?)", (str(ctx["trigger_ts"] + 1000),))
        if republish_exit:
            _publish(store, ctx["trigger_ts"] + 60_000,
                     state="NORMAL_STRONG_TREND")
        if open_epoch:
            store.create_epoch(ctx["trigger_id"])
        replay = (AsyncMock(return_value=replay_result)
                  if replay_result is not None else None)
        service = build_auto_unlock_service(store, replay=replay, **kwargs)
        now_ms = ctx["trigger_ts"] + now_offset
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), risk, now_ms)
        state = store.engine_state()
        assert state["state"] == "LOCKED", name
        assert state["lock_reason"] == DRAWDOWN_LOCK, name
        assert store.current_risk_cycle() is None, name
        assert store.cursor() == ctx["old_id"], name
        assert service.alert_sender.await_count == 0, name
        assert service._risk_result == "stale", name
        store.close()


async def test_auto_unlock_drains_read_events_then_unlocks(tmp_path):
    store, ctx = build_locked_store(tmp_path / "drain.sqlite3")
    queue = [{"e": "ORDER_TRADE_UPDATE"}]

    async def drain(epoch):
        if epoch is not None:
            return False
        queue.clear()
        return True

    service = build_auto_unlock_service(store, events=queue,
                                        replay=AsyncMock(side_effect=drain))
    now_ms = ctx["trigger_ts"] + 60_000
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    service._replay_read_events.assert_awaited_once_with(None)
    assert store.engine_state()["state"] == "FLAT"
    store.close()


async def test_auto_unlock_keeps_locked_when_drain_leaves_events(tmp_path):
    store, ctx = build_locked_store(tmp_path / "drain-partial.sqlite3")
    queue = [{"e": "ORDER_TRADE_UPDATE"}, {"e": "ORDER_TRADE_UPDATE"}]

    async def drain(epoch):
        if epoch is not None:
            return False
        queue.pop()  # 只消费一条，队列仍非空。
        return True

    service = build_auto_unlock_service(store, events=queue, replay=drain)
    await service._maybe_auto_unlock_risk_cycle(
        store.engine_state(), _risk_assessment(), ctx["trigger_ts"] + 60_000)
    assert store.engine_state()["state"] == "LOCKED"
    assert service.alert_sender.await_count == 0
    assert service._unlock_throttle_until > 0
    store.close()


async def test_auto_unlock_throttles_after_failure(tmp_path):
    store, ctx = build_locked_store(tmp_path / "throttle.sqlite3")
    service = build_auto_unlock_service(
        store, verify_identity=UnownedRecoveryActivity("identity differs"))
    await service._maybe_auto_unlock_risk_cycle(
        store.engine_state(), _risk_assessment(), ctx["trigger_ts"] + 60_000)
    assert store.engine_state()["state"] == "LOCKED"
    assert service._unlock_throttle_until > 0
    # 节流窗口内即使障碍解除也不再尝试。
    service.position_recovery.verify_identity = AsyncMock(return_value="pm")
    await service._maybe_auto_unlock_risk_cycle(
        store.engine_state(), _risk_assessment(), ctx["trigger_ts"] + 60_000)
    assert store.engine_state()["state"] == "LOCKED"
    service.position_recovery.verify_identity.assert_not_awaited()
    store.close()


async def test_auto_unlock_exchange_read_unavailable_propagates(tmp_path):
    store, ctx = build_locked_store(tmp_path / "read-down.sqlite3")
    service = build_auto_unlock_service(
        store, verify_flat=ExchangeReadUnavailable("server_backoff"))
    with pytest.raises(ExchangeReadUnavailable):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), ctx["trigger_ts"] + 60_000)
    assert store.engine_state()["state"] == "LOCKED"
    store.close()


async def test_auto_unlock_notify_failure_does_not_rollback(tmp_path):
    store, ctx = build_locked_store(tmp_path / "notify-fail.sqlite3")
    service = build_auto_unlock_service(store)
    service.alert_sender = AsyncMock(side_effect=RuntimeError("webhook down"))
    now_ms = ctx["trigger_ts"] + 60_000
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    # 通知失败只记 warning：解锁已提交（FLAT + 周期落库），缓存仍被清理。
    assert store.engine_state()["state"] == "FLAT"
    assert store.current_risk_cycle()["id"] == 1
    assert service._risk_result is None
    assert service._last_risk_ms == 0
    store.close()


async def test_technical_lock_after_unlock_blocks_second_auto_unlock(tmp_path):
    store, ctx = build_locked_store(tmp_path / "tech-after.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "FLAT"
    # 解锁后 start_grid 失败等技术锁：lock_reason 非纯 drawdown，自动解锁不再介入。
    store.set_engine_state("LOCKED", "position changed during grid start")
    assert service._is_auto_unlock_lock(store.engine_state()) is False
    # 该技术锁属于可恢复集合，由技术恢复路径接管而非等待人工。
    assert PositionLockRecovery(store, None).can_recover(
        store.engine_state()) is True
    store.close()


# ---------------------------------------------------------------------------
# 4. 重启场景
# ---------------------------------------------------------------------------

async def test_restart_recognizes_cycle_and_blocks_stale_signals(tmp_path):
    path = tmp_path / "restart.sqlite3"
    store, ctx = build_locked_store(path)
    store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.close()
    # 重启：新 DecisionStore 识别当前周期，旧信号被 cutoff 屏障挡住。
    store2 = DecisionStore(path)
    assert store2.current_risk_cycle()["id"] == 1
    assert store2.signal_cutoff_ms() == ctx["trigger_ts"] - 1
    pending = store2.pending_decisions()
    assert [row["decision_id"] for row in pending] == [ctx["trigger_id"]]
    assert store2.next_decision()["decision_id"] == ctx["trigger_id"]
    # 重启后 RiskTracker 按新周期计算峰值：initial_peak=300，权益不变 → ALLOW，
    # 且当日 checkpoint 挂在当前周期上。
    tracker = RiskTracker(store2, FakeRiskExchange("300"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    now = ctx["trigger_ts"] + 120_000
    result = await tracker.assess(now)
    assert result.status == RiskStatus.ALLOW
    assert store2.latest_equity_checkpoint(beijing_day(now))["cycle_id"] == 1
    store2.close()


async def test_restart_tracker_reaccumulates_drawdown_in_new_cycle(tmp_path):
    path = tmp_path / "restart-dd.sqlite3"
    store, ctx = build_locked_store(path)
    store.unlock_risk_cycle(**_unlock_kwargs(ctx))
    store.close()
    store2 = DecisionStore(path)
    # 新周期内权益回落 20 USDT：回撤重新累积并触发锁定（旧峰值不再兜底）。
    tracker = RiskTracker(store2, FakeRiskExchange("280"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(ctx["trigger_ts"] + 120_000)
    assert result.status == RiskStatus.EXIT_LOCKED
    assert result.reasons == ("drawdown_usdt",)
    store2.close()


# ---------------------------------------------------------------------------
# 5. P0-1 提交前并发复核（对照 race.py 三场景）
# ---------------------------------------------------------------------------

async def _run_race_scenario(tmp_path, mode):
    """复刻 race.py 的三场景：对账期间状态被污染，最终复核必须 abort 保持 LOCKED。

    mode: 'normal' 基线放行 / 'exit' 新退出信号落库 / 'stream' 用户流断开 /
    'time' 15m 行情过期。
    """
    store, ctx = build_locked_store(tmp_path / f"race-{mode}.sqlite3")
    trigger_ts = ctx["trigger_ts"]
    # 与 race.py 一致：clock[0] 默认 = ts+60000，time 模式跳到 ts+1741000。
    clock = [trigger_ts + (1_741_000 if mode == "time" else 60_000)]

    async def during(*_a):
        # 模拟 _verify_flat await 交易所 IO 期间的并发污染。
        if mode == "exit":
            clock[0] += 3_000
            _publish(store, trigger_ts + 62_000, state="NORMAL_STRONG_TREND")
        elif mode == "stream":
            service.stream.ready = False
        elif mode == "time":
            clock[0] = trigger_ts + 1_741_000

    service = build_auto_unlock_service(store, verify_flat=during)
    with patch("time.time", lambda: clock[0] / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), clock[0])
    return store, ctx


async def test_race_normal_still_unlocks(tmp_path):
    """基线：对账期间无污染 → 最终复核通过 → 解锁 FLAT。"""
    store, ctx = await _run_race_scenario(tmp_path, "normal")
    assert store.engine_state()["state"] == "FLAT"
    assert store.current_risk_cycle() is not None
    store.close()


async def test_race_exit_signal_during_reconciliation_keeps_locked(tmp_path):
    """对账期间新退出信号落库 → latest_decision 变化 → abort，仍 LOCKED。"""
    store, ctx = await _run_race_scenario(tmp_path, "exit")
    state = store.engine_state()
    assert state["state"] == "LOCKED"
    assert state["updated_at_ms"] == ctx["lock_at_ms"]
    assert store.current_risk_cycle() is None
    # 新退出信号已落库但不被 ack、cursor 未推进。
    assert store.latest_decision()["state"] == "NORMAL_STRONG_TREND"
    assert store.cursor() == ctx["old_id"]
    store.close()


async def test_race_stream_disconnect_during_reconciliation_keeps_locked(tmp_path):
    """对账期间用户流断开 → stream_not_ready_at_commit → abort，仍 LOCKED。"""
    store, ctx = await _run_race_scenario(tmp_path, "stream")
    state = store.engine_state()
    assert state["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    assert store.cursor() == ctx["old_id"]
    store.close()


async def test_race_stale_candles_during_reconciliation_keeps_locked(tmp_path):
    """对账期间 15m 行情过期 → klines_not_current_at_commit → abort，仍 LOCKED。"""
    store, ctx = await _run_race_scenario(tmp_path, "time")
    state = store.engine_state()
    assert state["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    assert store.cursor() == ctx["old_id"]
    store.close()


# ---------------------------------------------------------------------------
# 6. P0-1 最终复核专项：各易变状态被篡改时均 abort
# ---------------------------------------------------------------------------

async def test_finalize_gate_aborts_on_decision_id_change(tmp_path):
    """对账后触发决策被替换 → decision_id 不匹配 → abort，仍 LOCKED。"""
    store, ctx = build_locked_store(tmp_path / "gate-id.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000

    async def during(*_a):
        _publish(store, ctx["trigger_ts"] + 90_000)  # 新决策成为 latest。

    service.position_recovery._verify_flat = AsyncMock(side_effect=during)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    assert service._unlock_throttle_until == 0.0  # 条件不满足不节流
    store.close()


async def test_finalize_gate_aborts_on_engine_updated_at_change(tmp_path):
    """对账后 engine_state.updated_at_ms 被推进 → 不匹配 lock_at_ms → abort。"""
    store, ctx = build_locked_store(tmp_path / "gate-updated.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000

    async def during(*_a):
        # 模拟另一条路径把 engine_state 刷新（updated_at_ms 漂移）。
        store.conn.execute(
            "UPDATE engine_state SET updated_at_ms=? WHERE id=1",
            (ctx["lock_at_ms"] + 5_000,))

    service.position_recovery._verify_flat = AsyncMock(side_effect=during)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    store.close()


async def test_finalize_gate_aborts_on_journal_digest_change(tmp_path):
    """对账期间账本被写入 → digest 变化 → store 校验 4 失败 rollback → 仍 LOCKED。"""
    store, ctx = build_locked_store(tmp_path / "gate-digest.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000

    async def during(*_a):
        # 写入一条 protection（进入 digest 的 facts.protections）。
        store.conn.execute(
            "INSERT INTO protection(client_algo_id,epoch_id,side,trigger_price,status,"
            "exchange_algo_id) VALUES('digest-drift',?,'SELL','2100','NEW',NULL)",
            (ctx["epoch_id"],))

    service.position_recovery._verify_flat = AsyncMock(side_effect=during)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    store.close()


async def test_finalize_gate_aborts_on_risk_lock_origin_change(tmp_path):
    """对账后 grid_lock_origin 被改为其他原因 → origin 复核失败 → abort。"""
    store, ctx = build_locked_store(tmp_path / "gate-origin.sqlite3")
    service = build_auto_unlock_service(store)
    now_ms = ctx["trigger_ts"] + 60_000

    async def during(*_a):
        store.conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)",
            ("grid_lock_origin", json.dumps(
                dict(reason="risk: daily_usdt", at_ms=ctx["lock_at_ms"]))))

    service.position_recovery._verify_flat = AsyncMock(side_effect=during)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    store.close()


# ---------------------------------------------------------------------------
# 7. P0-01 最后竞态回归（对照 between.py 两反例）
#    校验 0：BEGIN IMMEDIATE 后重查最新决策；校验 9：effective_now 取事务内真实时钟。
# ---------------------------------------------------------------------------

def test_unlock_rejects_when_new_decision_superseded_trigger(tmp_path):
    """校验 0：触发后、拿写锁前另一连接插入新决策 → 最新决策已不是 trigger。

    复刻 between.py 的 exit 反例：先让一条 NORMAL_STRONG_TREND 新决策成为最新，
    再用原 trigger_id 调 unlock_risk_cycle。store 层校验 0 必须 raise
    （不再是最新决策），rollback 后仍 LOCKED、无周期/cutoff/审计、cursor 未动。
    """
    store, ctx = build_locked_store(tmp_path / "p001-exit.sqlite3")
    # 在调用 unlock 前先发布一条更新的退出类决策，使其成为 rowid 最大的最新决策。
    superseded_id = _publish(store, ctx["trigger_ts"] + 62_000,
                             state="NORMAL_STRONG_TREND")
    assert store.latest_decision()["decision_id"] == superseded_id
    now_ms = ctx["trigger_ts"] + 60_000
    with patch("time.time", lambda: now_ms / 1000):
        with pytest.raises(RuntimeError, match="no longer the latest decision"):
            store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=now_ms))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_rejects_when_clock_advances_past_candle_age(tmp_path):
    """校验 9：调用方 now_ms 仍在窗口内，但事务内真实时钟已推进到 K 线过期。

    复刻 between.py 的 time 反例：传 now_ms=trigger_ts+60000（fresh），同时 patch
    time.time 到 trigger_ts+1741000（15m K 线超 30min 有效期）。effective_now =
    max(now_ms, 真实时钟) = 过期时刻 → grid_candles_current 失败 → raises + 回滚。
    """
    store, ctx = build_locked_store(tmp_path / "p001-time.sqlite3")
    fresh_ms = ctx["trigger_ts"] + 60_000
    expired_ms = ctx["trigger_ts"] + 1_741_000
    with patch("time.time", lambda: expired_ms / 1000):
        with pytest.raises(RuntimeError, match="klines are no longer current"):
            store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=fresh_ms))
    assert_still_locked(store, ctx)
    store.close()


def test_unlock_accepts_future_synthetic_now_despite_real_clock(tmp_path):
    """校验 9 正向：合成 now_ms（未来时间）直调 store 不被真实时钟误杀。

    effective_now = max(now_ms, 真实时钟)；测试用 now_ms=trigger_ts+60000，真实
    时钟可能更早或更晚，取大值仍在 90min/30min 窗口内 → 解锁成功，FLAT + 周期落库。
    这保证既有合成 now_ms 直测不被引入 effective_now 的改动误杀。
    """
    store, ctx = build_locked_store(tmp_path / "p001-normal.sqlite3")
    now_ms = ctx["trigger_ts"] + 60_000
    cycle_id = store.unlock_risk_cycle(**_unlock_kwargs(ctx, now_ms=now_ms))
    assert cycle_id == 1
    assert store.engine_state()["state"] == "FLAT"
    assert store.current_risk_cycle() is not None
    store.close()


async def test_between_scenario_exit_keeps_locked_via_commit_hook(tmp_path):
    """service 层复刻 between.py exit：commit 钩子内用另一连接 publish 新退出信号。

    gate 通过后、store.unlock_risk_cycle 拿到写锁前，另一连接插入 NORMAL_STRONG_TREND。
    store 校验 0 拦截 → service 捕获异常保持 LOCKED，无周期落库。
    """
    store, ctx = build_locked_store(tmp_path / "between-exit.sqlite3")
    trigger_ts = ctx["trigger_ts"]
    now_ms = trigger_ts + 60_000
    orig = store.unlock_risk_cycle
    db_path = tmp_path / "between-exit.sqlite3"

    def commit_hook(*args, **kwargs):
        # 模拟 gate 之后、BEGIN IMMEDIATE 之前另一连接落库新退出信号。
        s2 = DecisionStore(db_path)
        _publish(s2, trigger_ts + 62_000, state="NORMAL_STRONG_TREND")
        s2.close()
        return orig(*args, **kwargs)

    store.unlock_risk_cycle = commit_hook
    service = build_auto_unlock_service(store)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    assert store.cursor() == ctx["old_id"]
    store.close()


async def test_between_scenario_time_keeps_locked_via_commit_hook(tmp_path):
    """service 层复刻 between.py time：commit 钩子内时钟跳到 K 线过期时刻。

    now_ms 传 fresh（trigger_ts+60000），但 store 内 effective_now 取真实时钟
    （patch 到 trigger_ts+1741000）→ 15m K 线超 30min → 校验 9 拦截 → 仍 LOCKED。
    """
    store, ctx = build_locked_store(tmp_path / "between-time.sqlite3")
    trigger_ts = ctx["trigger_ts"]
    fresh_ms = trigger_ts + 60_000
    clock = [fresh_ms]
    orig = store.unlock_risk_cycle

    def commit_hook(*args, **kwargs):
        # gate 之后、调用原语之前时钟前进到 K 线过期。
        clock[0] = trigger_ts + 1_741_000
        return orig(*args, **kwargs)

    store.unlock_risk_cycle = commit_hook
    service = build_auto_unlock_service(store)
    with patch("time.time", lambda: clock[0] / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), fresh_ms)
    assert store.engine_state()["state"] == "LOCKED"
    assert store.current_risk_cycle() is None
    assert store.cursor() == ctx["old_id"]
    store.close()


async def test_between_scenario_normal_unlocks_via_commit_hook(tmp_path):
    """service 层复刻 between.py normal 基线：无污染 → 最终复核通过 → 解锁 FLAT。"""
    store, ctx = build_locked_store(tmp_path / "between-normal.sqlite3")
    trigger_ts = ctx["trigger_ts"]
    now_ms = trigger_ts + 60_000
    service = build_auto_unlock_service(store)
    with patch("time.time", lambda: now_ms / 1000):
        await service._maybe_auto_unlock_risk_cycle(
            store.engine_state(), _risk_assessment(), now_ms)
    assert store.engine_state()["state"] == "FLAT"
    assert store.current_risk_cycle() is not None
    store.close()
