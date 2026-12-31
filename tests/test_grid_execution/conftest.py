"""test_grid_execution 共享 fixture。"""

import pytest


@pytest.fixture
def insert_risk_cycle():
    """向 risk_cycle 表插入一条周期（模拟 v6 解锁产物），返回新 cycle id。

    供 RiskTracker 峰值切分与 store 原语单元测试直接构造周期状态，
    不依赖完整 unlock 链路。
    """

    def _insert(store, initial_peak, *, prev_peak="303.35221400",
                prev_drawdown="3.35221400", opened_at_ms=1_800_100_000_000):
        store.conn.execute("""INSERT INTO risk_cycle
            (opened_at_ms,initial_peak_equity,prev_peak_equity,prev_drawdown_usdt,
             prev_lock_reason,trigger_decision_id,trigger_calculated_at_ms,
             audit_summary,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?)""",
            (opened_at_ms, str(initial_peak), str(prev_peak), str(prev_drawdown),
             "risk: drawdown_usdt", "grid-manual", opened_at_ms - 1000,
             "manual", opened_at_ms))
        return store.conn.execute(
            "SELECT id FROM risk_cycle ORDER BY id DESC LIMIT 1").fetchone()[0]

    return _insert
