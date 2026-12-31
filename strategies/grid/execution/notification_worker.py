"""Read-only PM grid fill reporting with an independent durable delivery ledger."""

import asyncio
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from .observer_journal import bind_notices, notice_identity, notice_path, verify_execution_identity
from .exchange import GridExchange
from .request_budget import GridObserverDeferred
from .notification_report import (
    PositionSnapshot, TradeFact, render_report, summarize,
)
from strategies.grid.realtime.delivery import WebhookSingleSender


logger = logging.getLogger(__name__)
DAY_MS = 24 * 60 * 60 * 1000


def healthcheck(path, now_ms=None) -> int:
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        data = json.loads(Path(path).read_text())
        age = now_ms - int(data["updated_at_ms"])
        return 0 if data.get("status") == "ok" and 0 <= age <= 120_000 else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


def write_heartbeat(path, status):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"updated_at_ms": int(time.time() * 1000),
                                     "status": status}))
    os.replace(temporary, path)


def number(value, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("invalid " + label) from exc
    if not result.is_finite():
        raise ValueError("invalid " + label)
    return result


# 兼容旧版只判断 next_attempt_ms 的回退路径。人工核实前禁止重发。
RECEIPT_UNKNOWN = (1 << 63) - 1


class NotificationWorker:
    def __init__(self, execution_db, notification_db, exchange, sender):
        execution_db = Path(execution_db).resolve()
        notification_db = Path(notification_db)
        notification_db.parent.mkdir(parents=True, exist_ok=True)
        self.execution = sqlite3.connect(execution_db.as_uri() + "?mode=ro", uri=True)
        self.execution.row_factory = sqlite3.Row
        self.notices = sqlite3.connect(notification_db)
        self.notices.row_factory = sqlite3.Row
        self.notices.execute("PRAGMA journal_mode=WAL")
        self.notices.execute("PRAGMA synchronous=FULL")
        self.notices.execute("""CREATE TABLE IF NOT EXISTS fact (
            order_id TEXT NOT NULL, trade_id TEXT NOT NULL,
            epoch_id INTEGER NOT NULL, side TEXT NOT NULL,
            quantity TEXT NOT NULL, price TEXT NOT NULL,
            realized_pnl TEXT NOT NULL, commission TEXT NOT NULL,
            commission_asset TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
            sent_at_ms INTEGER, next_attempt_ms INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(order_id,trade_id))""")
        if "trade_time_ms" not in {row[1] for row in self.notices.execute(
                "PRAGMA table_info(fact)")}:
            self.notices.execute("ALTER TABLE fact ADD COLUMN trade_time_ms INTEGER")
        self.notices.execute("""CREATE TABLE IF NOT EXISTS funding_day_v1(
            account TEXT NOT NULL, lo INTEGER NOT NULL, hi INTEGER NOT NULL,
            fees TEXT NOT NULL, PRIMARY KEY(account,lo,hi))""")
        self.exchange = exchange
        self.sender = sender

    def close(self):
        self.execution.close()
        self.notices.close()

    def _owned_fills(self):
        return self.execution.execute("""SELECT f.exchange_order_id, f.trade_id,
            f.quantity, f.price, f.created_at_ms, o.epoch_id, o.side,
            CASE WHEN o.role='STOP' THEN e.created_at_ms
                 ELSE o.created_at_ms END AS order_created_at_ms,
            o.exchange_order_id AS intent_order_id
            FROM fill f JOIN order_intent o USING(client_order_id)
            JOIN grid_epoch e ON e.id=o.epoch_id
            ORDER BY f.created_at_ms,f.rowid""").fetchall()

    def _epochs(self):
        return self.execution.execute(
            "SELECT id,created_at_ms,status FROM grid_epoch ORDER BY id").fetchall()

    def _facts(self):
        rows = self.notices.execute("SELECT * FROM fact ORDER BY created_at_ms,order_id,trade_id")
        return tuple(TradeFact(int(row["epoch_id"]), row["order_id"], row["trade_id"],
                               row["side"], number(row["quantity"], "quantity"),
                               number(row["price"], "price"),
                               number(row["realized_pnl"], "realized pnl"),
                               number(row["commission"], "commission"),
                               row["commission_asset"]) for row in rows)

    async def _sync_facts(self, now_ms):
        complete = True
        history=None
        history_start=None
        for row in self._owned_fills():
            order_id, trade_id = row["exchange_order_id"], row["trade_id"]
            if order_id != row["intent_order_id"]:
                raise ValueError("journal fill order ID mismatch")
            if self.notices.execute("SELECT 1 FROM fact WHERE order_id=? AND trade_id=?",
                                    (order_id, trade_id)).fetchone():
                continue
            start=int(row["order_created_at_ms"])
            if (os.getenv('GRID_DEFER_OPTIONAL_READS')=='1' and
                    getattr(self.exchange,'pm',None) is False and
                    callable(getattr(self.exchange,'trade_history',None)) and 0<=now_ms-start<DAY_MS):
                # Same account and same immutable end time, never reuse across cycles.
                if history is None or history_start>start:
                    history=await self.exchange.trade_history(start,now_ms)
                    if not isinstance(history,list) or len(history)>=1000:
                        raise ValueError("incomplete notification trades")
                    history_start=start
                trades=[v for v in history if str(v['orderId'])==order_id and
                        type(v.get('time')) is int and start<=v['time']<=now_ms]
            else:
                trades = await self.exchange.order_trades(int(order_id),start,now_ms)
            matches = [trade for trade in trades if
                       str(trade.get("orderId")) == order_id and
                       str(trade.get("id")) == trade_id and
                       trade.get("symbol") == "ETHUSDT" and
                       trade.get("side") == row["side"]]
            if len(matches) != 1:
                complete = False
                continue
            trade = matches[0]
            if (number(trade.get("qty"), "PM quantity") != number(row["quantity"], "journal quantity")
                    or number(trade.get("price"), "PM price") != number(row["price"], "journal price")
                    or trade.get("commissionAsset") != "USDT"):
                raise ValueError("PM fill or commission asset mismatches journal")
            realized = number(trade.get("realizedPnl"), "realized pnl")
            commission = number(trade.get("commission"), "commission")
            if commission < 0:
                raise ValueError("negative PM commission")
            with self.notices:
                self.notices.execute("""INSERT OR IGNORE INTO fact
                    (order_id,trade_id,epoch_id,side,quantity,price,realized_pnl,
                     commission,commission_asset,created_at_ms,trade_time_ms)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (order_id, trade_id, row["epoch_id"], row["side"],
                     row["quantity"], row["price"], str(realized),
                     str(commission), "USDT", row["created_at_ms"],
                     int(trade["time"]) if trade.get("time") else None))
        return complete

    async def _funding_slice(self, start, end):
        rows = await self.exchange.income(start, end)
        if not isinstance(rows, list) or len(rows) >= 1000:
            raise ValueError("incomplete income page")
        fees = []
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("time")) is not int
                    or not start <= row["time"] <= end or not row.get("incomeType")):
                raise ValueError("incomplete PM income evidence")
            if row["incomeType"] != "FUNDING_FEE":
                continue
            if row.get("symbol") != "ETHUSDT" or row.get("asset") != "USDT":
                raise ValueError("foreign funding in dedicated grid account")
            if row.get("tranId") is not None:
                key = str(row["tranId"])
                if key in seen:
                    raise ValueError("duplicate funding transaction")
                seen.add(key)
            fees.append((row["time"], str(number(row.get("income"), "funding"))))
        return fees

    async def _funding_totals(self, start, phase_start, now):
        # This journal belongs to the notifier alone. Never read or write a
        # trading/risk checkpoint here. The live binding is established in main.
        identity = notice_identity(self.notices)
        if identity:
            bound = self.execution.execute(
                "SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
            if identity != (bound[0] if bound else 'pm'):
                raise ValueError("funding account mismatch")
        if not 0 < start <= phase_start <= now:
            raise ValueError("invalid funding interval")
        total = phase = Decimal(0)
        cursor = start
        while cursor <= now:
            stop = min((cursor // DAY_MS + 1)*DAY_MS - 1, now)
            # Re-read today and yesterday so that recently posted adjustments
            # replace the previous view rather than being added to it.
            closed = identity is not None and stop < now - DAY_MS
            row = None
            if closed:
                row = self.notices.execute(
                    "SELECT fees FROM funding_day_v1 WHERE account=? AND lo=? AND hi=?",
                    (identity, cursor, stop)).fetchone()
            if row is None:
                fees = await self._funding_slice(cursor, stop)
                if closed:
                    # Commit a complete page before requesting the next one.
                    # Never hold a transaction during network IO.
                    with self.notices:
                        self.notices.execute("INSERT INTO funding_day_v1 VALUES(?,?,?,?)",
                                             (identity, cursor, stop, json.dumps(fees)))
            else:
                fees = json.loads(row[0])
            if not isinstance(fees, list) or len(fees) >= 1000:
                raise ValueError("invalid funding cache")
            for at, raw in fees:
                if type(at) is not int or not cursor <= at <= stop:
                    raise ValueError("funding outside cached interval")
                value = number(raw, "funding")
                total += value
                if at >= phase_start:
                    phase += value
            cursor = stop + 1
        return total, phase

    async def _position(self):
        rows = await self.exchange.position()
        if len(rows) != 1 or rows[0].get("positionSide") != "BOTH":
            raise ValueError("PM net position unavailable")
        row = rows[0]
        amount = number(row.get("positionAmt"), "position amount")
        return PositionSnapshot(
            amount, number(row.get("entryPrice", "0"), "entry price"),
            number(row.get("markPrice", "0"), "mark price"),
            number(row.get("unRealizedProfit", "0"), "unrealized pnl"))

    async def run_once(self, now_ms=None) -> int:
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        self.incomplete = not await self._sync_facts(now_ms)
        if self.incomplete:
            return 0
        epochs = self._epochs()
        if not epochs:
            return 0
        pending = self.notices.execute("""SELECT order_id,trade_id,next_attempt_ms,trade_time_ms,created_at_ms FROM fact
            WHERE sent_at_ms IS NULL
            ORDER BY created_at_ms,order_id,trade_id""").fetchall()
        delivered = 0
        totals = None
        facts=None
        for row in pending:
            if row["next_attempt_ms"] == RECEIPT_UNKNOWN:
                # 已隔离的未知回执不应饿死后续独立通知。
                continue
            if row["next_attempt_ms"] > now_ms:
                break
            if facts is None:
                facts = self._facts()
                by_id = {(f.order_id,f.trade_id):f for f in facts}
            fact = by_id[(row["order_id"],row["trade_id"])]
            current = epochs[-1]
            if totals is None:
                cumulative_funding, phase_funding = await self._funding_totals(
                    epochs[0]["created_at_ms"], current["created_at_ms"], now_ms)
                position = await self._position()
                totals = summarize(facts, current["id"], position,
                                   phase_funding, cumulative_funding)
            intent = self.execution.execute(
                "SELECT o.role FROM fill f JOIN order_intent o USING(client_order_id) "
                "WHERE f.exchange_order_id=? AND f.trade_id=?",
                (fact.order_id, fact.trade_id)).fetchone()
            body = render_report(
                fact, position, totals, role=intent["role"] if intent else None,
                recorded_ms=row["trade_time_ms"] or row["created_at_ms"],
                epoch_status=current["status"], pm=getattr(self.exchange, "pm", True) is not False)
            # 先持久化占用再发送。超时、退出或进程崩溃后不能假定未送达。
            with self.notices:
                claim = self.notices.execute("""UPDATE fact SET next_attempt_ms=?
                    WHERE order_id=? AND trade_id=? AND sent_at_ms IS NULL AND next_attempt_ms=?""",
                    (RECEIPT_UNKNOWN, fact.order_id, fact.trade_id, row["next_attempt_ms"]))
            if claim.rowcount != 1:
                continue
            outcome = await self.sender(body)
            with self.notices:
                if outcome is True:
                    self.notices.execute("""UPDATE fact SET sent_at_ms=?,next_attempt_ms=0
                        WHERE order_id=? AND trade_id=? AND sent_at_ms IS NULL""",
                        (now_ms, fact.order_id, fact.trade_id))
                    delivered += 1
                elif outcome is False:
                    self.notices.execute("""UPDATE fact SET next_attempt_ms=?
                        WHERE order_id=? AND trade_id=? AND sent_at_ms IS NULL""",
                        (now_ms + 30_000, fact.order_id, fact.trade_id))
                    break
                else:
                    logger.error("grid notification receipt unknown; manual verification required")
        return delivered


def hint(pending):
    try:
        from shared.work_priority import publish
        publish('notice',pending)
    except Exception:
        logger.warning("notification scheduling hint unavailable")


async def poll_notifications(worker, heartbeat, sleep=asyncio.sleep):
    deferred = 0
    while True:
        try:
            await worker.run_once()
            pending = isinstance(worker, NotificationWorker) and (
                worker.incomplete or worker.notices.execute(
                    "SELECT 1 FROM fact WHERE sent_at_ms IS NULL LIMIT 1"
                ).fetchone() is not None)
            hint(pending)
            write_heartbeat(heartbeat, "pending" if pending else "ok")
            if deferred:
                logger.info("grid notification resumed after %d deferred cycles", deferred)
            deferred = 0
        except GridObserverDeferred:
            # 60 秒整会反复落在同一分钟限额窗口末尾。只延后，不缩短交易所退避。
            hint(True)
            deferred += 1
            logger.info("grid notification deferred cycles=%d retry_seconds=67", deferred)
            await sleep(67)
            continue
        except Exception:
            hint(True)
            write_heartbeat(heartbeat, "error")
            logger.exception("grid notification cycle failed")
        await sleep(5)


async def main():
    env = dict(os.environ, GRID_EXECUTION_MODE="live")
    if not env.get("FEISHU_WEBHOOK_GRID"):
        raise ValueError("FEISHU_WEBHOOK_GRID required")
    exchange = GridExchange.readonly_from_env(env)
    execution_path = env.get("GRID_EXECUTION_DB", "/app/data/grid_execution.sqlite3")
    worker = NotificationWorker(
        execution_path, notice_path(env, exchange.pm),
        exchange, WebhookSingleSender())
    heartbeat = env.get("GRID_NOTIFICATION_HEARTBEAT",
                        "/app/data/grid_notification_heartbeat.json")
    try:
        identity = await exchange.journal_identity()
        verify_execution_identity(execution_path, identity)
        bind_notices(worker.notices, identity)
        await poll_notifications(worker, heartbeat)
    finally:
        worker.close()
        await exchange.close()


if __name__ == "__main__":
    if "--healthcheck" in sys.argv:
        raise SystemExit(healthcheck(os.getenv(
            "GRID_NOTIFICATION_HEARTBEAT", "/app/data/grid_notification_heartbeat.json")))
    asyncio.run(main())
