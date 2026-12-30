"""User Data Stream 本地 SQLite 证据库：建库、事件幂等写入、连接/缺口、快照与心跳。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

_INSERT_EVENT_SQL = (
    "INSERT OR IGNORE INTO stream_events "
    "(account_id, event_type, event_time_ms, transaction_time_ms, symbol, "
    " order_id, trade_id, client_order_id, dedupe_key, raw_json, received_at_ms) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_STATE_DEFAULTS = {
    "ws_connected": 0,
    "last_event_time_ms": None,
    "last_event_received_at_ms": None,
    "last_connected_at_ms": None,
    "last_disconnected_at_ms": None,
    "last_listen_key_created_at_ms": None,
    "last_listen_key_renewed_at_ms": None,
    "consecutive_failures": 0,
    "last_snapshot_error": None,
    "updated_at_ms": 0,
}
_STATE_COLUMNS = tuple(_STATE_DEFAULTS)


def open_store(db_path: Path, busy_timeout_ms: int) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


def open_store_readonly(db_path: Path, busy_timeout_ms: int) -> sqlite3.Connection:
    """只读打开（health/stats 用）：不执行 schema/WAL 写操作，避免干扰采集进程。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return conn


def insert_stream_event(conn: sqlite3.Connection, event: Dict[str, Any]) -> bool:
    """幂等写入事件；新增时同事务推进水位，返回是否新增。"""
    with conn:
        cursor = conn.execute(_INSERT_EVENT_SQL, (
            event["account_id"], event["event_type"], event["event_time_ms"],
            event["transaction_time_ms"], event["symbol"], event["order_id"],
            event["trade_id"], event["client_order_id"], event["dedupe_key"],
            event["raw_json"], event["received_at_ms"],
        ))
        inserted = (cursor.rowcount or 0) > 0
        if inserted:
            state = _load_state(conn, event["account_id"])
            previous = state.get("last_event_time_ms")
            latest = max(previous or 0, event["event_time_ms"])
            _save_state(conn, event["account_id"], {
                **state,
                "last_event_time_ms": latest,
                "last_event_received_at_ms": event["received_at_ms"],
                "updated_at_ms": event["received_at_ms"],
            })
        return inserted


def _load_state(conn: sqlite3.Connection, account_id: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM stream_state WHERE account_id = ?", (account_id,)).fetchone()
    if row is None:
        return dict(_STATE_DEFAULTS)
    return {key: row[key] for key in _STATE_COLUMNS}


def _save_state(conn: sqlite3.Connection, account_id: str,
                state: Dict[str, Any]) -> None:
    columns = ", ".join(_STATE_COLUMNS)
    placeholders = ", ".join("?" for _ in _STATE_COLUMNS)
    updates = ", ".join(f"{col}=excluded.{col}" for col in _STATE_COLUMNS)
    conn.execute(
        f"INSERT INTO stream_state (account_id, {columns}) "
        f"VALUES (?, {placeholders}) "
        f"ON CONFLICT(account_id) DO UPDATE SET {updates}",
        (account_id, *[state.get(col, _STATE_DEFAULTS[col]) for col in _STATE_COLUMNS]),
    )


def update_stream_state(conn: sqlite3.Connection, account_id: str,
                        now_ms: int, **fields: Any) -> None:
    unknown = set(fields) - set(_STATE_COLUMNS)
    if unknown:
        raise ValueError(f"未知 stream_state 字段: {sorted(unknown)}")
    with conn:
        state = _load_state(conn, account_id)
        state.update(fields)
        state["updated_at_ms"] = now_ms
        _save_state(conn, account_id, state)


def increment_failures(conn: sqlite3.Connection, account_id: str, now_ms: int) -> int:
    with conn:
        state = _load_state(conn, account_id)
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["consecutive_failures"] = failures
        state["updated_at_ms"] = now_ms
        _save_state(conn, account_id, state)
        return failures


def record_connection_start(conn: sqlite3.Connection, account_id: str,
                            listen_key_fingerprint: str, connected_at_ms: int) -> int:
    with conn:
        cursor = conn.execute(
            "INSERT INTO stream_connections "
            "(account_id, listen_key_fingerprint, connected_at_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?)",
            (account_id, listen_key_fingerprint, connected_at_ms, connected_at_ms))
        return int(cursor.lastrowid)


def update_connection_events(conn: sqlite3.Connection, connection_id: int,
                             events_received: int, now_ms: int) -> None:
    with conn:
        conn.execute(
            "UPDATE stream_connections SET events_received = ?, updated_at_ms = ? "
            "WHERE id = ?",
            (events_received, now_ms, connection_id))


def record_connection_end(conn: sqlite3.Connection, connection_id: int,
                          disconnected_at_ms: int, reason: str,
                          events_received: int,
                          gap_requires_reconcile: bool = True) -> None:
    with conn:
        conn.execute(
            "UPDATE stream_connections SET disconnected_at_ms = ?, "
            "disconnect_reason = ?, events_received = ?, "
            "gap_requires_reconcile = ?, updated_at_ms = ? WHERE id = ?",
            (disconnected_at_ms, reason, events_received,
             1 if gap_requires_reconcile else 0, disconnected_at_ms, connection_id))


def recover_open_connections(conn: sqlite3.Connection, account_id: str,
                             now_ms: int) -> int:
    """进程重启：把上次未关闭连接标记为需缺口核对。"""
    with conn:
        cursor = conn.execute(
            "UPDATE stream_connections SET disconnected_at_ms = ?, "
            "disconnect_reason = 'process_restart', gap_requires_reconcile = 1, "
            "updated_at_ms = ? WHERE account_id = ? AND disconnected_at_ms IS NULL",
            (now_ms, now_ms, account_id))
        return int(cursor.rowcount or 0)


def insert_snapshot(conn: sqlite3.Connection, account_id: str, kind: str,
                    fetched_at_ms: int, payload: Any) -> None:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with conn:
        conn.execute(
            "INSERT INTO account_snapshots "
            "(account_id, snapshot_kind, fetched_at_ms, payload_json, payload_sha256) "
            "VALUES (?, ?, ?, ?, ?)",
            (account_id, kind, fetched_at_ms, canonical, digest))


def update_heartbeat(conn: sqlite3.Connection, account_id: str, now_ms: int,
                     ws_connected: bool, *,
                     listen_key_created_at_ms: Optional[int] = None,
                     listen_key_renewed_at_ms: Optional[int] = None,
                     last_event_time_ms: Optional[int] = None,
                     connection_id: Optional[int] = None,
                     detail: Optional[str] = None) -> None:
    with conn:
        conn.execute(
            "INSERT INTO service_heartbeat "
            "(account_id, updated_at_ms, ws_connected, listen_key_created_at_ms, "
            " listen_key_renewed_at_ms, last_event_time_ms, connection_id, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET "
            "updated_at_ms=excluded.updated_at_ms, ws_connected=excluded.ws_connected, "
            "listen_key_created_at_ms=excluded.listen_key_created_at_ms, "
            "listen_key_renewed_at_ms=excluded.listen_key_renewed_at_ms, "
            "last_event_time_ms=excluded.last_event_time_ms, "
            "connection_id=excluded.connection_id, detail=excluded.detail",
            (account_id, now_ms, 1 if ws_connected else 0,
             listen_key_created_at_ms, listen_key_renewed_at_ms,
             last_event_time_ms, connection_id, detail))


def cleanup_old_events(conn: sqlite3.Connection, account_id: str,
                       retention_hours: float, now_ms: int) -> int:
    cutoff = int(now_ms - retention_hours * 3600 * 1000)
    with conn:
        cursor = conn.execute(
            "DELETE FROM stream_events WHERE account_id = ? AND received_at_ms < ?",
            (account_id, cutoff))
        return int(cursor.rowcount or 0)


def read_health(conn: sqlite3.Connection, account_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM service_heartbeat WHERE account_id = ?", (account_id,)).fetchone()
    return dict(row) if row is not None else None


def read_state(conn: sqlite3.Connection, account_id: str) -> Dict[str, Any]:
    return _load_state(conn, account_id)


def stats(conn: sqlite3.Connection, account_id: str) -> Dict[str, Any]:
    counts = {row[0]: row[1] for row in conn.execute(
        "SELECT event_type, COUNT(*) FROM stream_events WHERE account_id = ? "
        "GROUP BY event_type", (account_id,))}
    connections = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN disconnect_reason = 'process_restart' "
        "OR disconnect_reason IS NOT NULL THEN 1 ELSE 0 END) "
        "FROM stream_connections WHERE account_id = ?", (account_id,)).fetchone()
    snapshots = conn.execute(
        "SELECT COUNT(*) FROM account_snapshots WHERE account_id = ?",
        (account_id,)).fetchone()[0]
    return {
        "events": counts,
        "connections_total": int(connections[0] or 0),
        "connections_closed": int(connections[1] or 0),
        "snapshots": int(snapshots or 0),
        "state": read_state(conn, account_id),
        "heartbeat": read_health(conn, account_id),
    }
