import sqlite3
from decimal import Decimal

import pytest

from strategies.grid.execution.store import (
    SCHEMA_VERSION, SIGNAL_CUTOFF_KEYS, DecisionStore, migrate)


def test_requires_explicit_schema_migration(tmp_path):
    path = tmp_path / "execution.sqlite3"
    with pytest.raises(RuntimeError, match="schema"):
        DecisionStore(path)
    migrate(path)
    store = DecisionStore(path)
    assert store.next_decision() is None
    store.close()


def test_decision_insert_is_idempotent_and_cursor_requires_ack(tmp_path):
    path = tmp_path / "execution.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    payload = {"symbol": "ETHUSDT", "state": "OSCILLATION", "calculated_at_ms": 1000,
               "last_closed_kline_ms": {"15m": 900, "1h": 900, "4h": 900}}
    first = store.publish(payload, "hash")
    assert first == store.publish(payload, "hash")
    assert store.next_decision()["decision_id"] == first
    assert store.cursor() is None
    store.acknowledge(first)
    assert store.cursor() == first
    assert store.next_decision() is None
    store.close()


def test_schema_mismatch_refuses_startup(tmp_path):
    path = tmp_path / "execution.sqlite3"
    migrate(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE schema_meta SET value='999' WHERE key='version'")
    with pytest.raises(RuntimeError, match="schema"):
        DecisionStore(path)


def test_rejects_malformed_and_nonmonotonic_decisions(tmp_path):
    path = tmp_path / "execution.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    base = {"symbol": "ETHUSDT", "state": "OSCILLATION", "calculated_at_ms": 1000,
            "last_closed_kline_ms": {"15m": 900, "1h": 900, "4h": 900}}
    store.publish(base, "hash")
    with pytest.raises(ValueError):
        store.publish({**base, "calculated_at_ms": 999}, "hash")
    with pytest.raises(ValueError):
        store.publish({**base, "symbol": "BTCUSDT", "calculated_at_ms": 1001}, "hash")
    store.close()


def test_pending_backlog_can_be_advanced_only_to_a_published_decision(tmp_path):
    path = tmp_path / "execution.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    ids = []
    for i, state in enumerate(("OSCILLATION", "NORMAL_STRONG_TREND", "OSCILLATION")):
        ids.append(store.publish({"symbol": "ETHUSDT", "state": state,
            "calculated_at_ms": 1000 + i,
            "last_closed_kline_ms": {"15m": 900, "1h": 900, "4h": 900}}, "hash"))
    assert [row["decision_id"] for row in store.pending_decisions()] == ids
    with pytest.raises(ValueError):
        store.acknowledge_through("missing")
    store.acknowledge_through(ids[1])
    assert store.cursor() == ids[1]
    assert store.next_decision()["decision_id"] == ids[2]
    with pytest.raises(ValueError):
        store.acknowledge_through(ids[0])
    store.close()


# ---------------------------------------------------------------------------
# v6 风险周期原语（signal_cutoff_ms / latest_decision / risk_cycle / 屏障过滤）
# ---------------------------------------------------------------------------

def test_signal_cutoff_keys_and_signal_cutoff_ms(tmp_path):
    assert SIGNAL_CUTOFF_KEYS == (
        "stop_signal_cutoff_ms", "position_recovery_cutoff_ms",
        "risk_cycle_unlock_cutoff_ms")
    path = tmp_path / "cutoff.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    assert store.signal_cutoff_ms() == 0
    for key, value in (("stop_signal_cutoff_ms", 100),
                       ("position_recovery_cutoff_ms", 200)):
        store.conn.execute("INSERT INTO schema_meta(key,value) VALUES(?,?)",
                           (key, str(value)))
    assert store.signal_cutoff_ms() == 200
    store.conn.execute(
        "INSERT INTO schema_meta(key,value) VALUES('risk_cycle_unlock_cutoff_ms','300')")
    assert store.signal_cutoff_ms() == 300
    store.close()


def test_latest_decision_returns_newest_with_ids(tmp_path):
    path = tmp_path / "latest.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    assert store.latest_decision() is None
    for ts in (1000, 2000):
        store.publish({"symbol": "ETHUSDT", "state": "OSCILLATION",
                       "calculated_at_ms": ts, "executable": True,
                       "last_closed_kline_ms": {"15m": 900, "1h": 900, "4h": 900}},
                      "hash")
    latest = store.latest_decision()
    assert latest["calculated_at_ms"] == 2000
    assert latest["decision_id"].startswith("grid-")
    assert latest["config_hash"] == "hash"
    store.close()


def test_current_risk_cycle_orders_by_id_not_time(tmp_path):
    path = tmp_path / "cycle.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    assert store.current_risk_cycle() is None
    for opened_at in (5000, 1000):  # 第二条时间更早（时钟回拨），id 更大。
        store.conn.execute("""INSERT INTO risk_cycle
            (opened_at_ms,initial_peak_equity,prev_peak_equity,prev_drawdown_usdt,
             prev_lock_reason,trigger_decision_id,trigger_calculated_at_ms,
             audit_summary,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?)""",
            (opened_at, "300", "303.35221400", "3.35221400",
             "risk: drawdown_usdt", "grid-x", opened_at - 1, "audit", opened_at))
    assert store.current_risk_cycle()["opened_at_ms"] == 1000
    assert store.current_risk_cycle()["id"] == 2
    store.close()


def test_risk_cycle_peak_reads_exact_text_and_rejects_non_finite(tmp_path):
    path = tmp_path / "peak.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    assert store.risk_cycle_peak(1) is None
    store.conn.execute("""INSERT INTO risk_cycle
        (opened_at_ms,initial_peak_equity,prev_peak_equity,prev_drawdown_usdt,
         prev_lock_reason,trigger_decision_id,trigger_calculated_at_ms,
         audit_summary,created_at_ms) VALUES(1,'300','303.35221400','1',
         'risk: drawdown_usdt','grid-x',0,'audit',1)""")
    store.conn.execute("""INSERT INTO equity_checkpoint
        (day_beijing,baseline_equity,baseline_verified,equity,peak_equity,
         transfer_fingerprint,created_at_ms,cycle_id)
        VALUES('2026-12-29','300','1','299','299.5','none',1,1)""")
    store.conn.execute("""INSERT INTO equity_checkpoint
        (day_beijing,baseline_equity,baseline_verified,equity,peak_equity,
         transfer_fingerprint,created_at_ms,cycle_id)
        VALUES('2026-12-29','300','1','301','301.25321400','none',2,1)""")
    peak = store.risk_cycle_peak(1)
    # 原文本转 Decimal，保持精确小数位（不经过浮点 CAST 损耗）。
    assert peak == Decimal("301.25321400")
    assert str(peak) == "301.25321400"
    # 非有限文本防御：周期内仅有 NaN 峰值行时返回 None 而非 NaN。
    store.conn.execute("""INSERT INTO risk_cycle
        (opened_at_ms,initial_peak_equity,prev_peak_equity,prev_drawdown_usdt,
         prev_lock_reason,trigger_decision_id,trigger_calculated_at_ms,
         audit_summary,created_at_ms) VALUES(2,'300','303.35221400','1',
         'risk: drawdown_usdt','grid-x',0,'audit',2)""")
    store.conn.execute("""INSERT INTO equity_checkpoint
        (day_beijing,baseline_equity,baseline_verified,equity,peak_equity,
         transfer_fingerprint,created_at_ms,cycle_id)
        VALUES('2026-12-29','300','1','302','NaN','none',3,2)""")
    assert store.risk_cycle_peak(2) is None
    store.close()


def test_record_equity_checkpoint_persists_cycle_id(tmp_path):
    path = tmp_path / "checkpoint.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    store.record_equity_checkpoint("2026-12-29", Decimal("300"), Decimal("299"),
                                   Decimal("301"), 1000, verified=True,
                                   transfer_fingerprint="none", cycle_id=7)
    row = store.conn.execute(
        "SELECT cycle_id,peak_equity FROM equity_checkpoint").fetchone()
    assert row["cycle_id"] == 7
    assert row["peak_equity"] == "301"
    store.close()


def test_signal_cutoff_barrier_filters_stale_published_decisions(tmp_path):
    path = tmp_path / "barrier.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    older = store.publish({"symbol": "ETHUSDT", "state": "OSCILLATION",
                           "calculated_at_ms": 1000,
                           "last_closed_kline_ms": {"15m": 900, "1h": 900,
                                                    "4h": 900}}, "hash")
    store.acknowledge(older)
    store.conn.execute(
        "INSERT INTO schema_meta(key,value) VALUES('stop_signal_cutoff_ms','2000')")
    # 发布时间必须单调递增：先发布锁前旧信号（1999），再发布屏障之后的新信号（3000）。
    stale = store.publish({"symbol": "ETHUSDT", "state": "WEAK_TREND",
                           "calculated_at_ms": 1999,
                           "last_closed_kline_ms": {"15m": 1900, "1h": 1900,
                                                    "4h": 1900}}, "hash")
    newer = store.publish({"symbol": "ETHUSDT", "state": "WEAK_TREND",
                           "calculated_at_ms": 3000,
                           "last_closed_kline_ms": {"15m": 2900, "1h": 2900,
                                                    "4h": 2900}}, "hash")
    assert stale != newer
    # 旧决策时间早于屏障被过滤，即使其 rowid 在 cursor 之后发布。
    assert [row["decision_id"] for row in store.pending_decisions()] == [newer]
    store.conn.execute(
        "INSERT INTO schema_meta(key,value) VALUES('risk_cycle_unlock_cutoff_ms','3500')")
    assert [row["decision_id"] for row in store.pending_decisions()] == []
    assert store.cursor() == older
    store.close()


def test_schema_version_constant_is_six():
    assert SCHEMA_VERSION == 6
