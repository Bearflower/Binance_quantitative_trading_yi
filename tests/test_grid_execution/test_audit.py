"""inspect_journal 隔离快照审计回归测试（P0-2 v6 版本兼容 + risk_cycle blocker）。

构造最小隔离快照库：仅含 inspect_journal 读取所必需的表，engine_state 置 FLAT/None，
所有证据表为空，从而聚焦版本判断与 risk_cycle blocker 两条新语义。
"""
import sqlite3
from pathlib import Path

from strategies.grid.execution.audit import inspect_journal
from strategies.grid.execution.store import SCHEMA_VERSION


def _build_snapshot(path: Path, *, version: str, account_identity="acct-x",
                    engine_state=("FLAT", None), risk_cycle_rows=0):
    """构造最小隔离快照库。

    version: schema_meta['version']；engine_state: (state, lock_reason)；
    risk_cycle_rows: risk_cycle 表预置行数（0=空）。
    """
    conn = sqlite3.connect(str(path))
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE engine_state (id INTEGER PRIMARY KEY, state TEXT, lock_reason TEXT);
        CREATE TABLE grid_epoch (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE order_intent (client_order_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE protection (client_algo_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE pair (id INTEGER PRIMARY KEY);
        CREATE TABLE fill (exchange_order_id TEXT, trade_id TEXT, quantity TEXT,
                           client_order_id TEXT, price TEXT, created_at_ms INTEGER,
                           PRIMARY KEY(exchange_order_id, trade_id));
        CREATE TABLE order_event_failure (id INTEGER PRIMARY KEY);
        CREATE TABLE protection_cleanup (id INTEGER PRIMARY KEY);
        CREATE TABLE grid_move (id INTEGER PRIMARY KEY, stage TEXT);
        CREATE TABLE execution_cursor (id INTEGER PRIMARY KEY, decision_id TEXT);
        CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, payload_json TEXT,
                                created_at_ms INTEGER);
        CREATE TABLE equity_checkpoint (id INTEGER PRIMARY KEY, baseline_verified INTEGER);
        CREATE TABLE risk_cycle (id INTEGER PRIMARY KEY);
    """)
    cur.execute("INSERT INTO schema_meta VALUES('version', ?)", (version,))
    if account_identity:
        cur.execute("INSERT INTO schema_meta VALUES('account_identity', ?)",
                    (account_identity,))
    cur.execute("INSERT INTO engine_state VALUES(1, ?, ?)", engine_state)
    for i in range(risk_cycle_rows):
        cur.execute("INSERT INTO risk_cycle (id) VALUES (?)", (i + 1,))
    conn.commit()
    conn.close()


def test_v6_clean_snapshot_passes_metadata(tmp_path):
    """v6 干净快照：version=SCHEMA_VERSION 不触发 metadata blocker。"""
    path = tmp_path / "v6-clean.sqlite3"
    _build_snapshot(path, version=str(SCHEMA_VERSION))
    reasons = inspect_journal(str(path))
    assert "metadata" not in reasons
    assert "risk_cycle" not in reasons
    assert "state" not in reasons


def test_v5_legacy_snapshot_still_readable(tmp_path):
    """v5 历史快照：version='5' 被允许（向后兼容），不触发 metadata blocker。"""
    path = tmp_path / "v5-legacy.sqlite3"
    _build_snapshot(path, version="5")
    reasons = inspect_journal(str(path))
    assert "metadata" not in reasons
    assert "risk_cycle" not in reasons  # v5 库无该行，但 risk_cycle 表存在且为空


def test_unknown_version_triggers_metadata_blocker(tmp_path):
    """非 v5/v6 版本（如 '999'）→ metadata blocker。"""
    path = tmp_path / "future.sqlite3"
    _build_snapshot(path, version="999")
    reasons = inspect_journal(str(path))
    assert "metadata" in reasons


def test_risk_cycle_nonempty_is_blocker(tmp_path):
    """risk_cycle 表非空（已归档周期）→ 'risk_cycle' blocker。"""
    path = tmp_path / "rc.sqlite3"
    _build_snapshot(path, version=str(SCHEMA_VERSION), risk_cycle_rows=1)
    reasons = inspect_journal(str(path))
    assert "risk_cycle" in reasons


def test_non_flat_engine_state_is_blocker(tmp_path):
    """engine_state 非 FLAT/None → state blocker（既有语义回归）。"""
    path = tmp_path / "locked.sqlite3"
    _build_snapshot(path, version=str(SCHEMA_VERSION),
                    engine_state=("LOCKED", "risk: drawdown_usdt"))
    reasons = inspect_journal(str(path))
    assert "state" in reasons
