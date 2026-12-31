"""Durable decision handoff for the separate order-grid executor.

Migration is explicit. The signal producer and executor refuse incompatible schemas.
"""

import argparse
import fcntl
import hashlib
import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Optional

from strategies.grid.market_state import MarketState
from strategies.grid.execution.policy import (
    TRADABLE_STATES, grid_candles_current, grid_signal_usable)


SCHEMA_VERSION = 6


POSITION_MISMATCH_LOCK = "position does not match journal fills"
FILL_HANDLING_LOCK = "fill handling uncertain"
SETTLED_TECHNICAL_LOCKS = frozenset((
    "exchange reconciliation failed", "cancel result unknown during exit",
    "stop child reconciliation uncertain", "stop cancellation uncertain",
    "position changed during grid start",
    "exchange reads unavailable beyond protected window",
    "exchange reads unavailable without verified protection",
    "internal quota wait exceeded recovery window",
    "quota wait cannot confirm position protection",
))
CLEANUP_LOCKS = frozenset((
    "locked epoch requires reconciliation", "locked epoch cleanup uncertain",
    "locked position unavailable", "locked position protection uncertain",
))

# 信号 cutoff 屏障 key 集合（stop / 技术锁恢复 / 风险周期解锁三类），
# 在 _pending_rows 的 SQL 与 signal_cutoff_ms() 之间共用，避免两处硬编码不一致。
SIGNAL_CUTOFF_KEYS = (
    "stop_signal_cutoff_ms", "position_recovery_cutoff_ms", "risk_cycle_unlock_cutoff_ms",
)


def _cutoff_key_clause() -> str:
    """生成 SQL IN(...) 占位子句；常量固定，无注入风险。"""
    return ",".join("?" for _ in SIGNAL_CUTOFF_KEYS)


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_risk_cycle_schema(conn) -> None:
    """幂等确保 v6 新增结构存在（risk_cycle 表 + equity_checkpoint.cycle_id 列）。

    适用于全新库建表与 v5→v6 升级两条路径；已存在时不产生副作用。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS risk_cycle (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        opened_at_ms INTEGER NOT NULL,
        initial_peak_equity TEXT NOT NULL,
        prev_peak_equity TEXT NOT NULL,
        prev_drawdown_usdt TEXT NOT NULL,
        prev_lock_reason TEXT NOT NULL,
        trigger_decision_id TEXT NOT NULL,
        trigger_calculated_at_ms INTEGER NOT NULL,
        audit_summary TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS risk_cycle_opened ON risk_cycle(opened_at_ms,id)")
    # 先判列存在再 ADD COLUMN，保证迁移幂等；现存行的 cycle_id 保持 NULL（继承周期）。
    columns = {row[1] for row in conn.execute("PRAGMA table_info(equity_checkpoint)").fetchall()}
    if "cycle_id" not in columns:
        conn.execute("ALTER TABLE equity_checkpoint ADD COLUMN cycle_id INTEGER")


def migrate(path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        version_row = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
        existing = version_row[0] if version_row is not None else None
        if existing not in (None, "5", str(SCHEMA_VERSION)):
            raise RuntimeError("execution schema version mismatch")
        conn.execute("""CREATE TABLE IF NOT EXISTS decisions (
            decision_id TEXT PRIMARY KEY,
            calculated_at_ms INTEGER NOT NULL,
            payload_json TEXT NOT NULL,
            config_hash TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS decisions_time ON decisions(calculated_at_ms,decision_id)")
        conn.execute("""CREATE TABLE IF NOT EXISTS execution_cursor (
            id INTEGER PRIMARY KEY CHECK(id=1), decision_id TEXT REFERENCES decisions(decision_id)
        )""")
        conn.execute("INSERT OR IGNORE INTO execution_cursor(id,decision_id) VALUES(1,NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS grid_epoch (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            decision_id TEXT NOT NULL,
            plan_digest TEXT NOT NULL,
            levels_json TEXT,
            stop_loss_low TEXT,
            stop_loss_high TEXT,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            created_at_ms INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS order_intent (
            client_order_id TEXT PRIMARY KEY,
            epoch_id INTEGER NOT NULL REFERENCES grid_epoch(id),
            level_index INTEGER NOT NULL,
            role TEXT NOT NULL,
            side TEXT NOT NULL,
            price TEXT NOT NULL,
            quantity TEXT NOT NULL,
            status TEXT NOT NULL,
            exchange_order_id TEXT,
            executed_qty TEXT NOT NULL DEFAULT '0',
            created_at_ms INTEGER NOT NULL
        )""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_grid_level
            ON order_intent(epoch_id,level_index,role)
            WHERE status IN ('PREPARED','SENT','NEW','PARTIALLY_FILLED','UNKNOWN')""")
        conn.execute("""CREATE TABLE IF NOT EXISTS fill (
            exchange_order_id TEXT NOT NULL,
            trade_id TEXT NOT NULL,
            client_order_id TEXT NOT NULL REFERENCES order_intent(client_order_id),
            quantity TEXT NOT NULL,
            price TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            PRIMARY KEY(exchange_order_id,trade_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pair (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            epoch_id INTEGER NOT NULL REFERENCES grid_epoch(id),
            source_client_order_id TEXT NOT NULL,
            reverse_client_order_id TEXT NOT NULL UNIQUE,
            quantity TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PREPARED'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS protection (
            client_algo_id TEXT PRIMARY KEY,
            epoch_id INTEGER NOT NULL REFERENCES grid_epoch(id),
            side TEXT NOT NULL,
            trigger_price TEXT NOT NULL,
            status TEXT NOT NULL,
            exchange_algo_id TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS engine_state (
            id INTEGER PRIMARY KEY CHECK(id=1),
            state TEXT NOT NULL,
            lock_reason TEXT,
            updated_at_ms INTEGER NOT NULL
        )""")
        conn.execute("INSERT OR IGNORE INTO engine_state VALUES(1,'FLAT',NULL,?)",
                     (int(time.time() * 1000),))
        conn.execute("""CREATE TABLE IF NOT EXISTS equity_checkpoint (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day_beijing TEXT NOT NULL,
            baseline_equity TEXT NOT NULL,
            baseline_verified INTEGER NOT NULL,
            equity TEXT NOT NULL,
            peak_equity TEXT NOT NULL,
            transfer_fingerprint TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL
        )""")
        # v6 新增结构：risk_cycle 表 + equity_checkpoint.cycle_id 列。
        # 对 v5 库：在同一事务内升级，不改动既有 equity_checkpoint 行、不推进 cursor、
        # 不改动 engine_state/lock_reason（LOCKED 保持 LOCKED）。
        _ensure_risk_cycle_schema(conn)
        if existing != str(SCHEMA_VERSION):
            conn.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('version',?)",
                         (str(SCHEMA_VERSION),))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _validate(payload: Mapping) -> None:
    if payload.get("symbol") != "ETHUSDT":
        raise ValueError("decision symbol must be ETHUSDT")
    state = payload.get("state")
    if state not in MarketState.__members__:
        raise ValueError("invalid decision state")
    if not isinstance(payload.get("calculated_at_ms"), int) or payload["calculated_at_ms"] <= 0:
        raise ValueError("invalid decision timestamp")
    times = payload.get("last_closed_kline_ms")
    if not isinstance(times, dict) or set(times) != {"15m", "1h", "4h"}:
        raise ValueError("missing Kline close timestamps")
    if any(not isinstance(value, int) or value < 0 for value in times.values()):
        raise ValueError("invalid Kline close timestamp")


class DecisionStore:
    def __init__(self, path):
        self.conn = _connect(Path(path))
        try:
            row = self.conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
            if row is None or row[0] != str(SCHEMA_VERSION):
                raise RuntimeError("execution schema version mismatch")
            self.conn.execute("SELECT decision_id FROM decisions LIMIT 1")
        except sqlite3.Error as exc:
            self.conn.close()
            raise RuntimeError("execution schema missing; run migration") from exc
        except Exception:
            self.conn.close()
            raise

    def close(self):
        self.conn.close()

    def bind_account(self, identity: str) -> None:
        """在订单恢复前核对账本归属；无标记的旧执行数据来自 PM。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # Version 5 alone does not establish compatible restart semantics.
            # Do not consume a foreign active chain or bypass its refresh barrier.
            if self.conn.execute("""SELECT 1 FROM schema_meta
                    WHERE key GLOB 'grid_active_chain:*' OR key='grid_refresh_after'
                    LIMIT 1""").fetchone():
                raise RuntimeError("grid handoff requires compatible reader and review")
            row = self.conn.execute(
                "SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
            if row is not None:
                if row[0] != identity:
                    raise RuntimeError("grid journal belongs to another account")
            else:
                if identity != "pm":
                    has_history = self.conn.execute("""SELECT
                        EXISTS(SELECT 1 FROM grid_epoch) OR
                        EXISTS(SELECT 1 FROM equity_checkpoint) OR
                        EXISTS(SELECT 1 FROM execution_cursor WHERE decision_id IS NOT NULL) OR
                        EXISTS(SELECT 1 FROM engine_state WHERE state != 'FLAT')
                    """).fetchone()[0]
                    if has_history:
                        raise RuntimeError("classic account requires a fresh grid journal")
                    # 首次绑定后只处理后续信号，防止重放切换前的旧决策。
                    self.conn.execute("""UPDATE execution_cursor SET decision_id=
                        (SELECT decision_id FROM decisions ORDER BY rowid DESC LIMIT 1)
                        WHERE id=1""")
                self.conn.execute(
                    "INSERT INTO schema_meta(key,value) VALUES('account_identity',?)",
                    (identity,))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def publish(self, payload: Mapping, config_hash: str) -> str:
        _validate(payload)
        if not config_hash:
            raise ValueError("config hash required")
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256((canonical + config_hash).encode()).hexdigest()
        decision_id = "grid-" + digest[:32]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT MAX(calculated_at_ms) FROM decisions").fetchone()
            if row[0] is not None and payload["calculated_at_ms"] < row[0]:
                raise ValueError("decision timestamp moved backwards")
            self.conn.execute("""INSERT OR IGNORE INTO decisions
                (decision_id,calculated_at_ms,payload_json,config_hash,created_at_ms)
                VALUES(?,?,?,?,?)""", (decision_id, payload["calculated_at_ms"], canonical,
                                      config_hash, int(time.time() * 1000)))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return decision_id

    def cursor(self) -> Optional[str]:
        row = self.conn.execute("SELECT decision_id FROM execution_cursor WHERE id=1").fetchone()
        return row[0]

    def next_decision(self) -> Optional[dict]:
        rows = self._pending_rows(limit=1)
        row = rows[0] if rows else None
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        _validate(payload)
        payload["decision_id"] = row["decision_id"]
        payload["config_hash"] = row["config_hash"]
        return payload

    def _pending_rows(self, limit=None):
        cursor = self.cursor()
        if cursor is None:
            cursor_rowid = 0
        else:
            current = self.conn.execute("SELECT rowid FROM decisions WHERE decision_id=?",
                                        (cursor,)).fetchone()
            if current is None:
                raise RuntimeError("execution cursor has no decision")
            cursor_rowid = current[0]
        # A producer can publish an already calculated signal after stop settlement.
        # cutoff key 集合包含 stop / position_recovery / risk_cycle_unlock 三类屏障，
        # 确保旧周期锁定前/锁期间的旧信号绝不重放。
        sql = f"""SELECT * FROM decisions WHERE rowid>? AND calculated_at_ms >
            COALESCE((SELECT MAX(CAST(value AS INTEGER)) FROM schema_meta
                      WHERE key IN ({_cutoff_key_clause()})),0) ORDER BY rowid"""
        if limit is not None:
            return self.conn.execute(sql + " LIMIT ?", (cursor_rowid, *SIGNAL_CUTOFF_KEYS, limit)).fetchall()
        return self.conn.execute(sql, (cursor_rowid, *SIGNAL_CUTOFF_KEYS)).fetchall()

    def pending_decisions(self) -> list[dict]:
        result = []
        for row in self._pending_rows():
            payload = json.loads(row["payload_json"])
            _validate(payload)
            payload["decision_id"] = row["decision_id"]
            payload["config_hash"] = row["config_hash"]
            result.append(payload)
        return result

    def acknowledge_through(self, decision_id: str) -> None:
        """Advance past superseded signals only after caller made the account safe."""
        rows = self._pending_rows()
        if decision_id not in {row["decision_id"] for row in rows}:
            raise ValueError("decision is not pending")
        self.conn.execute("UPDATE execution_cursor SET decision_id=? WHERE id=1",
                          (decision_id,))

    def acknowledge(self, decision_id: str) -> None:
        next_item = self.next_decision()
        if next_item is None or next_item["decision_id"] != decision_id:
            raise ValueError("decision is not next")
        self.conn.execute("UPDATE execution_cursor SET decision_id=? WHERE id=1", (decision_id,))

    def acknowledge_after_action(self, decision_id, epoch_id):
        # Stop settlement supersedes the in-flight decision during reconciliation.
        if epoch_id is None or not self.stopped_epoch(epoch_id):
            self.acknowledge(decision_id)

    def create_epoch(self, decision_id: str, plan_digest: str = "", *,
                     levels=None, stop_loss_low=None, stop_loss_high=None) -> int:
        if not decision_id:
            raise ValueError("decision ID required")
        row = self.conn.execute("""INSERT INTO grid_epoch
            (decision_id,plan_digest,levels_json,stop_loss_low,stop_loss_high,
             created_at_ms) VALUES(?,?,?,?,?,?)""",
            (decision_id, plan_digest,
             json.dumps([str(level) for level in levels]) if levels else None,
             str(stop_loss_low) if stop_loss_low is not None else None,
             str(stop_loss_high) if stop_loss_high is not None else None,
             int(time.time() * 1000)))
        return row.lastrowid

    def active_epoch_id(self) -> Optional[int]:
        rows = self.conn.execute("""SELECT id FROM grid_epoch
            WHERE status='ACTIVE' ORDER BY id DESC""").fetchall()
        if len(rows) > 1:
            raise RuntimeError("multiple active grid epochs")
        return rows[0][0] if rows else None

    def close_epoch(self, epoch_id: int) -> None:
        row = self.conn.execute("""UPDATE grid_epoch SET status='CLOSED'
            WHERE id=? AND status='ACTIVE'""", (epoch_id,))
        if row.rowcount != 1:
            raise ValueError("epoch not active")

    def retire_flat_handoff(self, epoch_id: int, reason: str) -> None:
        """Close the old epoch after its resting orders and protections settled."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            state = self.engine_state()
            if (state["state"] != "PAUSED" or state["lock_reason"] != reason
                    or self.active_epoch_id() != epoch_id or self.stopped_epoch(epoch_id)
                    or self.active_orders() or self.active_protections()):
                raise RuntimeError("grid handoff is not settled")
            self.close_epoch(epoch_id)
            self.set_engine_state("FLAT")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def epoch(self, epoch_id: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM grid_epoch WHERE id=?", (epoch_id,)).fetchone()
        return dict(row) if row else None

    def prepare_order(self, epoch_id: int, level_index: int, role: str,
                      side: str, price, quantity, client_order_id: str) -> dict:
        if not client_order_id.startswith("eg-") or side not in ("BUY", "SELL"):
            raise ValueError("invalid order intent")
        if Decimal(str(quantity)) <= 0 or Decimal(str(price)) <= 0:
            raise ValueError("invalid order amount")
        try:
            self.conn.execute("""INSERT INTO order_intent
                (client_order_id,epoch_id,level_index,role,side,price,quantity,status,created_at_ms)
                VALUES(?,?,?,?,?,?,?,'PREPARED',?)""",
                (client_order_id, epoch_id, level_index, role, side, str(price),
                 str(quantity), int(time.time() * 1000)))
        except sqlite3.IntegrityError as exc:
            raise ValueError("duplicate active order intent") from exc
        return self.get_order(client_order_id)

    def reject_reverse(self, source, draft):
        """Retain the failed allocation for identity and audit, release zero fills."""
        import json
        key = draft.client_order_id
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            order = self.get_order(key)
            parent = self.get_order(source)
            links = self.conn.execute(
                "SELECT epoch_id,source_client_order_id,quantity,status FROM pair "
                "WHERE reverse_client_order_id=?", (key,)).fetchall()
            if (not order or not parent or len(links)!=1 or links[0][1]!=source
                    or links[0][0]!=parent['epoch_id'] or order['epoch_id']!=parent['epoch_id']
                    or links[0][3]!='PREPARED' or Decimal(links[0][2])!=draft.quantity
                    or order['role']!='REVERSE' or order['status']!='PREPARED'
                    or order['side']!=draft.side or Decimal(order['price'])!=draft.price
                    or Decimal(order['quantity'])!=draft.quantity or order['exchange_order_id'] is not None
                    or Decimal(order['executed_qty']) or self.fills(key)
                    or self.conn.execute("SELECT 1 FROM schema_meta WHERE key=?",
                                         ('grid_paused_pair:'+key,)).fetchone()):
                raise ValueError('contradictory reverse rejection')
            self.conn.execute("UPDATE order_intent SET status='REJECTED' WHERE client_order_id=?", (key,))
            self.conn.execute("UPDATE pair SET status='REJECTED' WHERE reverse_client_order_id=?", (key,))
            self.conn.execute("INSERT INTO schema_meta VALUES(?,?)",
                              ('order_rejection:'+key, json.dumps(dict(api_code=-5022,
                               source=source, observed_at_ms=int(time.time()*1000), intent=order))))
            self.conn.execute('COMMIT')
        except BaseException:
            self.conn.execute('ROLLBACK')
            raise

    def discard_prepared_reverse(self, client_id):
        """Release a draft pair that has never been sent to the exchange."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            order = self.get_order(client_id)
            if (order is None or order["role"] != "REVERSE"
                    or order["status"] != "PREPARED" or order["exchange_order_id"] is not None
                    or Decimal(order["executed_qty"]) != 0):
                raise ValueError("reverse draft cannot be discarded")
            self.conn.execute("DELETE FROM schema_meta WHERE key=?", ("grid_paused_pair:" + client_id,))
            self.conn.execute("DELETE FROM pair WHERE reverse_client_order_id=?", (client_id,))
            self.conn.execute("DELETE FROM order_intent WHERE client_order_id=?", (client_id,))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def record_event_failure(self, event, error):
        payload = json.dumps({key: event[key] for key in ("e", "E", "T", "o") if key in event},
                             sort_keys=True)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS order_event_failure(
            event_hash TEXT PRIMARY KEY, observed_ms INTEGER NOT NULL,
            payload_json TEXT NOT NULL, error TEXT NOT NULL)""")
        self.conn.execute("INSERT OR IGNORE INTO order_event_failure VALUES(?,?,?,?)",
            (hashlib.sha256(payload.encode()).hexdigest(), int(time.time()*1000),
             payload, type(error).__name__ + ": " + str(error)))

    def get_order(self, client_order_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM order_intent WHERE client_order_id=?",
                                (client_order_id,)).fetchone()
        return dict(row) if row else None

    def adjacent_level(self, source, levels):
        # 暂停减仓单不再产生反向敞口；重启或信号恢复后仍沿用此持久约束。
        if self.conn.execute("SELECT 1 FROM schema_meta WHERE key=?",
                             ("grid_paused_pair:" + source["client_order_id"],)).fetchone():
            return None
        target = source['level_index'] + (1 if source['side'] == 'BUY' else -1)
        exists = self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='grid_trailing'").fetchone()
        window = (self.conn.execute('SELECT * FROM grid_trailing WHERE epoch_id=?',
                                   (source['epoch_id'],)).fetchone() if exists else None)
        if window:
            if self.conn.execute('SELECT 1 FROM grid_retired_obligation WHERE client_order_id=?',
                                 (source['client_order_id'],)).fetchone():
                return None
            lower, upper = window['lower_index'], window['upper_index']
            pending = self.conn.execute("SELECT payload_json FROM grid_move WHERE epoch_id=? AND stage!='DONE'",
                                        (source['epoch_id'],)).fetchone()
            if pending:
                proposed = json.loads(pending[0])
                if proposed.get('outcome') != 'ABORTED':
                    lower, upper = proposed['lower_index'], proposed['upper_index']
            if source['role'] == 'REVERSE' and not lower <= target <= upper:
                return None
            from .trailing_store import TrailingStore
            return target, TrailingStore(self).level(source['epoch_id'], target)
        return (target, Decimal(levels[target])) if 0 <= target < len(levels) else None

    def unsubmitted_move_draft(self, client_id):
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='grid_move'").fetchone():
            return False
        return bool(self.conn.execute("SELECT 1 FROM grid_move WHERE add_client_id=? AND stage IN ('ADD_READY','RESTORE_READY')",
                                      (client_id,)).fetchone())

    def active_orders(self) -> list:
        rows = self.conn.execute("""SELECT * FROM order_intent
            WHERE status IN ('PREPARED','SENT','NEW','PARTIALLY_FILLED','UNKNOWN')""").fetchall()
        return [dict(row) for row in rows]

    def pair_sources(self, epoch_id: int) -> list:
        # Keep the original snapshot order. Only canonical text zero can be
        # skipped here. Other spellings retain the engine's exact Decimal check.
        rows = self.conn.execute("""SELECT * FROM order_intent
            WHERE epoch_id=? AND role IN ('ENTRY','REVERSE') AND executed_qty != '0'
            ORDER BY created_at_ms,rowid""", (epoch_id,))
        return [dict(row) for row in rows]

    def reconciliation_orders(self):
        """Skip exact zero only when no trade row exists, including late fills."""
        return self.conn.execute("""SELECT * FROM order_intent
            WHERE executed_qty != '0' OR client_order_id IN
                  (SELECT client_order_id FROM fill)
            ORDER BY created_at_ms,rowid""").fetchall()

    def exposure_index(self):
        """Same pre-request ownership snapshot without sorting old terminal intents."""
        return {r['client_order_id']: r for r in self.conn.execute(
            'SELECT client_order_id,role,side,price,quantity,executed_qty FROM order_intent')}

    def all_orders(self) -> list:
        rows = self.conn.execute("SELECT * FROM order_intent ORDER BY created_at_ms,rowid").fetchall()
        return [dict(row) for row in rows]

    def record_order(self, client_order_id: str, exchange_order_id: str,
                     status: str, executed_qty) -> None:
        if status not in ("PREPARED", "SENT", "NEW", "PARTIALLY_FILLED",
                          "FILLED", "CANCELED", "EXPIRED", "UNKNOWN"):
            raise ValueError("invalid order status")
        if Decimal(str(executed_qty)) < 0:
            raise ValueError("negative executed quantity")
        row = self.conn.execute("""UPDATE order_intent SET exchange_order_id=?,
            status=?,executed_qty=? WHERE client_order_id=?""",
            (str(exchange_order_id), status, str(executed_qty), client_order_id))
        if row.rowcount != 1:
            raise ValueError("unknown order intent")

    def record_maker_rejection(self, client_id):
        """Retain the prepared intent and the explicit -5022 venue denial."""
        import json
        self.conn.execute('BEGIN IMMEDIATE')
        try:
            row = self.get_order(client_id)
            if (not row or row['role'] != 'ENTRY' or row['status'] != 'PREPARED'
                    or row['exchange_order_id'] or Decimal(row['executed_qty']) != 0
                    or self.fills(client_id)):
                raise ValueError('maker rejection conflicts with journal')
            self.conn.execute("UPDATE order_intent SET status='REJECTED' WHERE client_order_id=?", (client_id,))
            self.conn.execute('INSERT INTO schema_meta(key,value) VALUES(?,?)',
                ('order_rejection:'+client_id, json.dumps(dict(api_code=-5022,
                 reason='GTX_ORDER_REJECT', observed_at_ms=int(time.time()*1000),
                 intent={key: row[key] for key in ('client_order_id', 'epoch_id',
                         'role', 'side', 'price', 'quantity')}))))
            self.conn.execute('COMMIT')
        except Exception:
            self.conn.execute('ROLLBACK')
            raise

    def record_fill(self, client_order_id: str, exchange_order_id: str,
                    trade_id: str, quantity, price) -> bool:
        if Decimal(str(quantity)) <= 0 or Decimal(str(price)) <= 0:
            raise ValueError("invalid fill")
        row = self.conn.execute("""INSERT OR IGNORE INTO fill
            (exchange_order_id,trade_id,client_order_id,quantity,price,created_at_ms)
            VALUES(?,?,?,?,?,?)""", (str(exchange_order_id), str(trade_id),
                client_order_id, str(quantity), str(price), int(time.time() * 1000)))
        return row.rowcount == 1

    def fills(self, client_order_id: str) -> list:
        rows = self.conn.execute("SELECT * FROM fill WHERE client_order_id=?",
                                 (client_order_id,)).fetchall()
        return [dict(row) for row in rows]

    def all_fills(self) -> list:
        rows = self.conn.execute("""SELECT fill.*,order_intent.side
            FROM fill JOIN order_intent USING(client_order_id)""").fetchall()
        return [dict(row) for row in rows]

    def engine_state(self) -> dict:
        return dict(self.conn.execute("SELECT * FROM engine_state WHERE id=1").fetchone())

    def set_engine_state(self, state: str, reason: Optional[str] = None) -> None:
        if state not in ("FLAT", "ACTIVE", "PAUSED", "EXITING", "LOCKED"):
            raise ValueError("invalid engine state")
        current = self.engine_state()
        if current["state"] == "LOCKED" and state != "LOCKED":
            raise RuntimeError("locked state requires explicit operator unlock")
        now = int(time.time() * 1000)
        self.conn.execute("SAVEPOINT engine_state_change")
        try:
            if state == "LOCKED":
                if current["state"] != "LOCKED":
                    origin = dict(reason=reason, at_ms=now, epoch_id=self.active_epoch_id())
                    self.conn.execute("INSERT OR REPLACE INTO schema_meta VALUES('grid_lock_origin',?)",
                                      (json.dumps(origin),))
                else:
                    origin_row = self.conn.execute(
                        "SELECT value FROM schema_meta WHERE key='grid_lock_origin'").fetchone()
                    origin = json.loads(origin_row[0]) if origin_row else dict(
                        reason=current["lock_reason"], at_ms=current["updated_at_ms"])
                step = json.dumps(dict(reason=reason, at_ms=now, origin=origin))
                key = "grid_lock_step:%s:%s" % (
                    origin["at_ms"], hashlib.sha256(str(reason).encode()).hexdigest()[:16])
                self.conn.execute("INSERT OR IGNORE INTO schema_meta VALUES(?,?)", (key, step))
                if current["state"] == "LOCKED" and (
                        reason == current["lock_reason"] or reason in CLEANUP_LOCKS
                        or reason == POSITION_MISMATCH_LOCK):
                    self.conn.execute("RELEASE engine_state_change")
                    return
            self.conn.execute("""UPDATE engine_state SET state=?,lock_reason=?,updated_at_ms=?
                WHERE id=1""", (state, reason, now))
            self.conn.execute("RELEASE engine_state_change")
        except BaseException:
            self.conn.execute("ROLLBACK TO engine_state_change")
            self.conn.execute("RELEASE engine_state_change")
            raise

    def latest_epoch(self) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM grid_epoch ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def pair_progress_snapshot(self):
        """Exact, local comparison only. No serialization or durable proof reuse."""
        cursor = self.conn.cursor()
        cursor.row_factory = None
        try:
            return (
                cursor.execute("SELECT * FROM order_intent ORDER BY created_at_ms,rowid").fetchall(),
                cursor.execute("SELECT fill.*,order_intent.side FROM fill JOIN order_intent USING(client_order_id)").fetchall(),
                cursor.execute("SELECT * FROM protection ORDER BY client_algo_id").fetchall(),
                cursor.execute("SELECT * FROM grid_epoch ORDER BY id DESC LIMIT 1").fetchone(),
                cursor.execute("""SELECT key,value FROM schema_meta WHERE key IN
                    ('account_identity','grid_lock_origin') ORDER BY key""").fetchall(),
            )
        finally:
            cursor.close()

    def recovery_journal_digest(self):
        """Bind independent checks to the same persisted account and facts."""
        facts = dict(orders=self.all_orders(), fills=self.all_fills(),
                     protections=[dict(row) for row in self.conn.execute(
                         "SELECT * FROM protection ORDER BY client_algo_id")],
                     epoch=self.latest_epoch(),
                     identity=[tuple(row) for row in self.conn.execute(
                         "SELECT key,value FROM schema_meta WHERE key IN "
                         "('account_identity','grid_lock_origin') ORDER BY key")])
        return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()

    def finish_position_recovery(self, locked_at_ms: int, epoch_id: int, checked_trades: int,
                                 recovered_at_ms: int, *, reason=POSITION_MISMATCH_LOCK,
                                 journal_digest=None) -> bool:
        """Commit the scoped unlock and the fresh-signal barrier together."""
        if reason not in SETTLED_TECHNICAL_LOCKS | {
                POSITION_MISMATCH_LOCK, FILL_HANDLING_LOCK, "position unavailable while exiting"}:
            return False
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            state = self.engine_state()
            epoch = self.latest_epoch()
            recovered = (
                state["state"] == "LOCKED" and state["lock_reason"] == reason
                and state["updated_at_ms"] == locked_at_ms < recovered_at_ms
                and epoch is not None and epoch["id"] == epoch_id and epoch["status"] == "CLOSED"
                and self.active_epoch_id() is None and not self.active_orders()
                and not self.active_protections()
                and (journal_digest is None or self.recovery_journal_digest() == journal_digest)
            )
            if recovered:
                recovery = dict(epoch_id=epoch_id, locked_at_ms=locked_at_ms,
                                recovered_at_ms=recovered_at_ms, checked_trades=checked_trades,
                                reason=reason, journal_digest=journal_digest)
                self.conn.execute("INSERT INTO schema_meta VALUES(?,?)", (
                    "grid_recovery:%s:%s" % (epoch_id, locked_at_ms), json.dumps(recovery)))
                # A verified settled recovery also retires the scheduling fence.
                # Otherwise its persisted expired deadline would immediately relock FLAT.
                quota = self.conn.execute("SELECT value FROM schema_meta WHERE key='grid_quota_wait'").fetchone()
                if quota:
                    wait = json.loads(quota[0])
                    self.conn.execute("INSERT OR REPLACE INTO schema_meta VALUES(?,?)", (
                        'grid_quota_retired:'+str(wait['started_ms']),
                        json.dumps(dict(wait, reason='verified_flat_recovery', retired_ms=recovered_at_ms))))
                    self.conn.execute("DELETE FROM schema_meta WHERE key='grid_quota_wait'")
                self.conn.execute("UPDATE engine_state SET state='FLAT',lock_reason=NULL,updated_at_ms=? WHERE id=1",
                                  (recovered_at_ms,))
                self.conn.executemany("INSERT OR REPLACE INTO schema_meta VALUES(?,?)", (
                    ("position_recovery_cutoff_ms", str(recovered_at_ms)),
                    ("last_position_recovery", json.dumps({
                        "epoch_id": epoch_id, "locked_at_ms": locked_at_ms,
                        "recovered_at_ms": recovered_at_ms, "checked_trades": checked_trades,
                        "reason": reason,
                    })),
                ))
            self.conn.execute("COMMIT")
            return recovered
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def active_protections(self) -> list:
        rows = self.conn.execute("""SELECT * FROM protection
            WHERE status IN ('PREPARED','NEW','UNKNOWN')""").fetchall()
        return [dict(row) for row in rows]

    def prepare_stop_cleanup(self, client_algo_id: str) -> tuple:
        """Durably fence a cancellation before sending it, including on restart."""
        self.conn.execute("""CREATE TABLE IF NOT EXISTS protection_cleanup (
            client_algo_id TEXT PRIMARY KEY REFERENCES protection(client_algo_id),
            started_at_ms INTEGER NOT NULL, last_error TEXT
        )""")
        inserted = self.conn.execute("""INSERT OR IGNORE INTO protection_cleanup
            (client_algo_id,started_at_ms) VALUES(?,?)""",
            (client_algo_id, int(time.time() * 1000))).rowcount == 1
        row = self.conn.execute("SELECT * FROM protection_cleanup WHERE client_algo_id=?",
                                (client_algo_id,)).fetchone()
        return dict(row), inserted

    def record_stop_cleanup_failure(self, client_algo_id: str, error: Exception) -> None:
        self.conn.execute("UPDATE protection_cleanup SET last_error=? WHERE client_algo_id=?",
                          (repr(error), client_algo_id))

    def record_protection(self, client_algo_id: str, status: str,
                          exchange_algo_id: Optional[str] = None) -> None:
        if status not in ("PREPARED", "NEW", "CANCELED", "TRIGGERED", "UNKNOWN"):
            raise ValueError("invalid protection status")
        row = self.conn.execute("""UPDATE protection
            SET status=?,exchange_algo_id=COALESCE(exchange_algo_id,?)
            WHERE client_algo_id=? AND
            (? IS NULL OR exchange_algo_id IS NULL OR exchange_algo_id=?)""",
            (status, exchange_algo_id, client_algo_id, exchange_algo_id, exchange_algo_id))
        if row.rowcount != 1:
            raise ValueError("unknown protection intent")

    def stopped_epoch(self, epoch_id: int) -> bool:
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key='last_stopped_epoch'").fetchone()
        return row is not None and int(row[0]) == epoch_id

    def settle_stop(self, epoch_id: int, client_algo_id=None, *, status="TRIGGERED") -> None:
        """Persist the stop, exit state and signal barrier as one journal fact."""
        if status not in ("TRIGGERED", "CANCELED"):
            raise ValueError("invalid terminal stop status")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if client_algo_id is not None:
                self.conn.execute("""UPDATE protection SET status=?
                    WHERE epoch_id=? AND client_algo_id=?""", (status, epoch_id, client_algo_id))
            if self.active_epoch_id() == epoch_id:
                if not self.stopped_epoch(epoch_id):
                    now_ms = int(time.time() * 1000)
                    self.conn.execute("""UPDATE execution_cursor SET decision_id=(
                        SELECT decision_id FROM decisions ORDER BY rowid DESC LIMIT 1)
                        WHERE id=1""")
                    self.conn.executemany("INSERT OR REPLACE INTO schema_meta VALUES(?,?)", (
                        ("last_stopped_epoch", str(epoch_id)),
                        ("stop_signal_cutoff_ms", str(now_ms))))
                if self.engine_state()["state"] not in ("LOCKED", "EXITING"):
                    self.set_engine_state("EXITING")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def recover_legacy_stop(self) -> None:
        row = self.conn.execute("""SELECT p.epoch_id FROM protection p
            JOIN grid_epoch e ON e.id=p.epoch_id
            WHERE p.status='TRIGGERED' AND e.status='ACTIVE' LIMIT 1""").fetchone()
        if row and (not self.stopped_epoch(row[0]) or
                    self.engine_state()["state"] not in ("LOCKED", "EXITING")):
            self.settle_stop(row[0])

    def latest_equity_checkpoint(self, day_beijing: str) -> Optional[dict]:
        row = self.conn.execute("""SELECT * FROM equity_checkpoint
            WHERE day_beijing=? ORDER BY id DESC LIMIT 1""", (day_beijing,)).fetchone()
        return dict(row) if row else None

    def record_equity_checkpoint(self, day_beijing: str, baseline_equity,
                                 equity, peak_equity, observed_at_ms: int,
                                 *, verified: bool, transfer_fingerprint: str,
                                 cycle_id: Optional[int] = None) -> None:
        for value in (baseline_equity, equity, peak_equity):
            if Decimal(str(value)) <= 0:
                raise ValueError("invalid equity checkpoint")
        self.conn.execute("""INSERT INTO equity_checkpoint
            (day_beijing,baseline_equity,baseline_verified,equity,peak_equity,
             transfer_fingerprint,created_at_ms,cycle_id) VALUES(?,?,?,?,?,?,?,?)""",
            (day_beijing, str(baseline_equity), int(verified), str(equity),
             str(peak_equity), transfer_fingerprint, observed_at_ms, cycle_id))

    # ------------------------------------------------------------------
    # v6 风险周期（risk_cycle）查询与原子解锁原语
    # ------------------------------------------------------------------

    def current_risk_cycle(self) -> Optional[dict]:
        """返回最新创建的（id 最大）risk_cycle 字典或 None。

        按 id 而非 opened_at_ms 排序，避免时钟回拨导致取错周期。
        """
        row = self.conn.execute(
            "SELECT * FROM risk_cycle ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def risk_cycle_peak(self, cycle_id: int) -> Optional[Decimal]:
        """返回该 cycle 内 equity_checkpoint 最大 peak_equity（Decimal）或 None。

        取原始文本行再转 Decimal，避免 MAX(CAST AS NUMERIC) 浮点精度损失，
        与 risk_tracker 旧全表峰值查询的精确口径保持一致。
        """
        row = self.conn.execute(
            "SELECT peak_equity FROM equity_checkpoint WHERE cycle_id=? "
            "ORDER BY CAST(peak_equity AS NUMERIC) DESC LIMIT 1", (cycle_id,)).fetchone()
        if row is None or row["peak_equity"] is None:
            return None
        try:
            value = Decimal(str(row["peak_equity"]))
        except (ValueError, ArithmeticError):
            return None
        return value if value.is_finite() else None

    def risk_lock_origin(self) -> Optional[dict]:
        """读取 grid_lock_origin JSON；缺失返回 None。"""
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key='grid_lock_origin'").fetchone()
        if row is None:
            return None
        try:
            origin = json.loads(row[0])
        except (ValueError, TypeError):
            return None
        return origin if isinstance(origin, dict) else None

    def latest_decision(self) -> Optional[dict]:
        """返回最新 rowid 的决策（解析 payload、_validate、附 decision_id/config_hash）。"""
        row = self.conn.execute(
            "SELECT * FROM decisions ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        _validate(payload)
        payload["decision_id"] = row["decision_id"]
        payload["config_hash"] = row["config_hash"]
        return payload

    def signal_cutoff_ms(self) -> int:
        """返回 schema_meta 中三类 cutoff key 的最大值（缺失按 0 处理）。"""
        rows = self.conn.execute(
            f"SELECT CAST(value AS INTEGER) AS v FROM schema_meta "
            f"WHERE key IN ({_cutoff_key_clause()})", SIGNAL_CUTOFF_KEYS).fetchall()
        return max((row["v"] for row in rows if row["v"] is not None), default=0)

    def unlock_risk_cycle(self, *, lock_at_ms: int, lock_reason: str,
                          new_peak_equity, prev_peak_equity, prev_drawdown_usdt,
                          daily_loss_usdt, trigger_decision_id: str,
                          trigger_calculated_at_ms: int, audit_summary: str,
                          recovered_at_ms: int, now_ms: int,
                          expected_journal_digest=None) -> int:
        """原子解锁风险周期：归档旧周期证据 → 新建风险周期 → engine_state 置 FLAT → 写 cutoff 屏障 → 写审计。

        返回新 risk_cycle 的 id；任何校验失败 rollback + raise，不产生部分写入。
        注意：此原语内部用受控 UPDATE 绕过 set_engine_state 的"LOCKED 需显式解锁"保护；
        普通路径仍应通过 set_engine_state，不得滥用此原语。

        now_ms：调用方在提交前用 fresh_now_ms 传入的当前墙钟毫秒；在 INSERT 之前用它
        重新核验触发决策仍新鲜可用（grid_signal_usable）且周期 K 线仍有效
        （grid_candles_current）。该复核是事务内的最后一道并发屏障，闭合"对账期间信号
        变陈旧/被新退出信号覆盖"的窗口。

        两道事务内屏障（2026-12-31 闭合 P0-01 最后竞态）：
        校验 0：拿到写锁后立即重查最新决策，必须仍是 trigger_decision_id——闭合
        "_finalize_unlock_gate 通过之后、BEGIN IMMEDIATE 之前"被另一连接插入新
        NORMAL_STRONG_TREND/退出类决策的窗口；否则 rollback，不产生任何写入。
        校验 9：用事务内实际当前时钟 effective_now = max(now_ms, time.time()*1000)
        做新鲜度/K 线复核——闭合"gate 通过之后、调用本原语之前时钟前进使 15m K 线
        超 30min 有效期"的窗口；生产时钟推进到过期会被拦截，而既有测试用合成
        now_ms（未来时间）直调本原语不会被真实时钟误杀。
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # 校验 0（P0-01 最后竞态）：拿到写锁后第一时间确认触发决策仍是最新决策。
            # 必须在任何读取/写入之前执行，确保"复核时刻"与"事务起点"一致；新退出
            # 信号一旦落库，rowid 更大，本查询即不匹配 → RuntimeError → rollback。
            latest_row = self.conn.execute(
                "SELECT decision_id FROM decisions ORDER BY rowid DESC LIMIT 1").fetchone()
            if latest_row is None or latest_row[0] != trigger_decision_id:
                raise RuntimeError("trigger decision is no longer the latest decision")
            state = self.engine_state()
            # 校验 1：engine_state 必须处于 LOCKED、lock_reason 精确匹配、updated_at_ms == lock_at_ms。
            if (state["state"] != "LOCKED"
                    or state["lock_reason"] != lock_reason
                    or state["updated_at_ms"] != lock_at_ms):
                raise RuntimeError("engine state does not match locked risk cycle")
            # 校验 2：无 active epoch、无普通/条件挂单、无保护、旧轮次已关闭。
            epoch = self.latest_epoch()
            if (self.active_epoch_id() is not None
                    or self.active_orders() or self.active_protections()
                    or epoch is None or epoch["status"] != "CLOSED"):
                raise RuntimeError("account is not flat for risk cycle unlock")
            # 校验 3：触发信号必须存在且 rowid > 当前 cursor rowid，时间严格大于 lock 时刻与既有 cutoff。
            cursor = self.cursor()
            cursor_rowid = 0
            if cursor is not None:
                cur = self.conn.execute(
                    "SELECT rowid FROM decisions WHERE decision_id=?", (cursor,)).fetchone()
                if cur is None:
                    raise RuntimeError("execution cursor has no decision")
                cursor_rowid = cur[0]
            trig = self.conn.execute(
                "SELECT rowid FROM decisions WHERE decision_id=?", (trigger_decision_id,)).fetchone()
            if trig is None:
                raise RuntimeError("trigger decision not found in journal")
            if trig[0] <= cursor_rowid:
                raise RuntimeError("trigger decision is not newer than cursor")
            if trigger_calculated_at_ms <= lock_at_ms:
                raise RuntimeError("trigger decision is not newer than lock")
            existing_cutoff = self.signal_cutoff_ms()
            if trigger_calculated_at_ms <= existing_cutoff:
                raise RuntimeError("trigger decision is not newer than existing cutoff")
            # 校验 4：账本逐笔对账一致。
            if expected_journal_digest is not None:
                if self.recovery_journal_digest() != expected_journal_digest:
                    raise RuntimeError("journal digest changed during risk cycle unlock")
            # 校验 5：new_peak_equity > 0 且为有限 Decimal。
            new_peak = Decimal(str(new_peak_equity))
            if not new_peak.is_finite() or new_peak <= 0:
                raise ValueError("new peak equity must be finite and positive")
            # 校验 6：旧周期证据入参必须为有限 Decimal 且非负，避免 str(None) 入库。
            def _nonneg(name, value):
                try:
                    parsed = Decimal(str(value))
                except (ValueError, ArithmeticError):
                    raise ValueError(f"{name} must be a finite Decimal")
                if not parsed.is_finite() or parsed < 0:
                    raise ValueError(f"{name} must be finite and non-negative")
                return parsed
            prev_peak = _nonneg("prev_peak_equity", prev_peak_equity)
            prev_drawdown = _nonneg("prev_drawdown_usdt", prev_drawdown_usdt)
            daily_loss = _nonneg("daily_loss_usdt", daily_loss_usdt)
            # 校验 7：恢复时刻必须严格晚于锁定时刻。
            if recovered_at_ms <= lock_at_ms:
                raise ValueError("recovered_at_ms must be newer than lock_at_ms")
            # 校验 8：触发决策必须是可用于开仓的业务信号（非平仓/无效），
            # 避免原语被误用为用平仓/无效信号解锁。
            trig_row = self.conn.execute(
                "SELECT payload_json FROM decisions WHERE decision_id=?", (trigger_decision_id,)).fetchone()
            trig_payload = json.loads(trig_row[0])
            if (trig_payload.get("state") not in TRADABLE_STATES
                    or trig_payload.get("executable") is not True):
                raise RuntimeError("trigger decision is not a tradable executable signal")
            feasibility = trig_payload.get("feasibility") or {}
            if feasibility.get("feasible") is not True:
                raise RuntimeError("trigger decision is not feasible")
            # 校验 9（P0-1 并发屏障，2026-12-31 加固）：在 INSERT 之前用事务内实际
            # 当前时钟 effective_now 重新核验触发决策仍新鲜可用且周期 K 线仍有效。
            # effective_now = max(调用方 now_ms, 事务内真实墙钟)：生产时钟在 gate
            # 之后推进到过期会被真实时钟拦截；既有测试用合成 now_ms（未来时间）
            # 直调本原语时，effective_now 仍取 now_ms，不会被真实时钟误杀。
            effective_now = max(int(now_ms), int(time.time() * 1000))
            if not grid_signal_usable(trig_payload, effective_now):
                raise RuntimeError("trigger decision is no longer fresh or tradable")
            if not grid_candles_current(trig_payload, effective_now):
                raise RuntimeError("trigger decision klines are no longer current")
            # 写入 1：归档旧周期证据（只 INSERT，不 UPDATE/DELETE）。
            row = self.conn.execute("""INSERT INTO risk_cycle
                (opened_at_ms,initial_peak_equity,prev_peak_equity,prev_drawdown_usdt,
                 prev_lock_reason,trigger_decision_id,trigger_calculated_at_ms,
                 audit_summary,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?)""",
                (recovered_at_ms, str(new_peak), str(prev_peak_equity),
                 str(prev_drawdown_usdt), lock_reason, trigger_decision_id,
                 trigger_calculated_at_ms, audit_summary, recovered_at_ms))
            cycle_id = row.lastrowid
            # 写入 2：engine_state 置 FLAT，清 lock_reason（受控 UPDATE，绕过 set_engine_state 保护）。
            self.conn.execute("""UPDATE engine_state
                SET state='FLAT',lock_reason=NULL,updated_at_ms=? WHERE id=1""",
                (recovered_at_ms,))
            # 写入 3：cutoff = max(锁定时刻, 触发信号 calculated_at_ms - 1, 既有 cutoff)。
            # 必须 < trigger_calculated_at_ms，以允许触发信号本身通过 _pending_rows 的严格 >。
            cutoff = max(lock_at_ms, trigger_calculated_at_ms - 1, existing_cutoff)
            if cutoff >= trigger_calculated_at_ms:
                raise RuntimeError("computed cutoff must be below trigger time")
            self.conn.execute("""INSERT OR REPLACE INTO schema_meta(key,value)
                VALUES('risk_cycle_unlock_cutoff_ms',?)""", (str(cutoff),))
            # 写入 4：审计记录。
            audit = dict(cycle_id=cycle_id, prev_peak_equity=str(prev_peak_equity),
                         prev_drawdown_usdt=str(prev_drawdown_usdt),
                         daily_loss_usdt=str(daily_loss_usdt), lock_reason=lock_reason,
                         trigger_decision_id=trigger_decision_id,
                         trigger_calculated_at_ms=trigger_calculated_at_ms,
                         lock_at_ms=lock_at_ms, recovered_at_ms=recovered_at_ms,
                         cutoff=cutoff, journal_digest=expected_journal_digest,
                         new_cycle_id=cycle_id)
            self.conn.execute("INSERT INTO schema_meta(key,value) VALUES(?,?)",
                              (f"grid_risk_cycle_unlock:{cycle_id}", json.dumps(audit)))
            self.conn.execute("COMMIT")
            return cycle_id
        except Exception:
            self.conn.execute("ROLLBACK")
            raise


class ExecutionLock:
    """OS file lock held for the executor's entire lifetime."""

    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.file.close()
            self.file = None
            raise RuntimeError("execution lock is held") from exc
        return self

    def __exit__(self, *_):
        if self.file is not None:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            self.file.close()
            self.file = None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-path", required=True)
    args = parser.parse_args()
    migrate(args.db_path)
