"""采集合约账户近期成交、已实现盈亏、手续费和资金费原始事实。

按最多七天分窗；先读账户收入中的币种，再合并本地订单币种采集成交。
只写 execution_fact_*，不修改策略交易记录或资金分配。
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import hashlib
from contextlib import asynccontextmanager

from shared.accounting.account_cutover import account_cutover_ms, collection_window, coverage_watermark, FILL_SOURCES
from shared.accounting.collector_recovery import verify_collector_ledger
from scripts.export_execution_facts import (
    ExecutionFactExporter, _build_client_from_env, _maybe_open_sink,
    _maybe_close_sink,
)


MAX_CHUNK_MS = 7 * 24 * 60 * 60 * 1000
MAX_BACKFILL_WINDOWS = 2  # Total per run, in addition to the current rolling window.
from shared.accounting.economic_ledger import INCOME_TYPES, income_windows
BEIJING = timezone(timedelta(hours=8))
_SYMBOL_SQL = (
    "SELECT DISTINCT symbol FROM trading.trade_records "
    "WHERE executed_at >= $1 AND executed_at < $2 AND symbol IS NOT NULL "
    "AND (account_id = $3 OR account_id IS NULL)"
)
_INCOME_SYMBOL_SQL = (
    "SELECT DISTINCT symbol FROM trading.execution_fact_income "
    "WHERE account_id = $1 AND event_time_utc >= $2 AND event_time_utc < $3 "
    "AND symbol IS NOT NULL AND symbol <> ''"
)
_HISTORICAL_FILL_SYMBOL_SQL = """SELECT DISTINCT symbol FROM trading.execution_fact_fill
    WHERE account_id=$1 AND trade_time_utc >= $2 AND trade_time_utc <= $3
    AND symbol IS NOT NULL AND symbol <> ''"""
_FILL_COVERAGE_SQL = """SELECT source,account_id,income_type,symbol,window_start_ms,
    covered_until_ms,page_complete,request_status FROM trading.execution_fact_cursor
    WHERE account_id=$1 AND symbol=$2 AND income_type IS NULL"""



async def _monthly_frontier(db, account, symbol, cutover, target):
    """单次只读快照内分批合并经典账户历史，避免整段游标在 Python 堆中常驻。"""
    if (account_cutover_ms(account) != cutover
            or not callable(getattr(type(db), 'consume_readonly', None))):
        rows = await db.fetch_all(_FILL_COVERAGE_SQL, account, symbol)
        return coverage_watermark(rows, account, cutover, target, FILL_SOURCES, None, symbol)

    # PM 及其归档的覆盖终点至多为切点，无法推进从切点开始的经典水位。
    query = _FILL_COVERAGE_SQL + " AND source=$3 ORDER BY window_start_ms"
    frontier = cutover
    previous = None
    batch = []

    def flush():
        nonlocal frontier
        if batch:
            frontier = coverage_watermark(batch, account, frontier, target,
                                          FILL_SOURCES, None, symbol)
            batch.clear()

    def consume(row):
        nonlocal previous
        left = int(row['window_start_ms'])
        if previous is not None and left < previous:
            raise ValueError('monthly_cursor_order')
        previous = left
        batch.append(row)
        if len(batch) >= 512:
            flush()

    await db.consume_readonly(query, account, symbol, FILL_SOURCES[1], consume=consume)
    flush()
    return frontier


@asynccontextmanager
async def collector_writer_lock(db, account_id, *, wait_seconds=0):
    """All upgraded collector entry points share one account writer lease.

    Deployment must stop legacy processes/host jobs which do not use this lock.
    The session connection stays acquired until the bounded collection ends.
    """
    key = int.from_bytes(hashlib.sha256(('execution-facts-writer:'+account_id).encode()).digest()[:8],
                         'big', signed=True)
    budget = wait_seconds if wait_seconds > 0 else 5.0
    deadline = asyncio.get_running_loop().time() + budget
    manager = db.pool.acquire()
    connection = await asyncio.wait_for(manager.__aenter__(), timeout=budget)
    try:
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError('execution_facts_writer_busy')
            acquired = await asyncio.wait_for(
                connection.fetchval('SELECT pg_try_advisory_lock($1::bigint)', key), timeout=remaining)
            if acquired:
                break
            if wait_seconds <= 0:
                raise RuntimeError('execution_facts_writer_busy')
            await asyncio.sleep(min(.25, max(0, deadline-asyncio.get_running_loop().time())))
        yield
    finally:
        try:
            # Also unlock when a canceled SQL response leaves acquisition unknown.
            await asyncio.wait_for(connection.execute('SELECT pg_advisory_unlock($1::bigint)', key), 2)
        except BaseException:
            if hasattr(connection, 'terminate'):
                connection.terminate()
            raise
        finally:
            await asyncio.wait_for(manager.__aexit__(None, None, None), 2)



class CoveragePreservingSink:
    """Keep a previously complete proof when a refresh fails or is shorter.

    Used under the account writer lease. New failure cursors remain visible;
    refreshing an existing completed key must not erase its proven prefix.
    ExportResult still reports the new attempt failure independently.
    """
    def __init__(self, sink, *, replay_partial=True):
        self.sink = sink
        self.replay_partial = replay_partial
        self.write_failed = False

    def __getattr__(self, name):
        return getattr(self.sink, name)

    async def _write(self, method, facts):
        try:
            await getattr(self.sink, method)(facts)
        except BaseException:
            self.write_failed = True
            raise

    async def upsert_income(self, facts):
        await self._write('upsert_income', facts)

    async def upsert_fills(self, facts):
        await self._write('upsert_fills', facts)

    async def _load_strict(self, *args):
        if hasattr(self.sink, 'db'):
            # The legacy sink loader swallows DB read errors. A preservation
            # decision must fail closed instead of treating that as no old proof.
            from shared.execution_facts_sink import _SQL_CURSOR_LOAD, _cursor_from_row
            row = await self.sink.db.fetch_one(_SQL_CURSOR_LOAD, *args)
            return _cursor_from_row(row) if row is not None else None
        return await self.sink.load_cursor(*args)

    async def load_cursor(self, *args):
        old = await self._load_strict(*args)
        if not self.replay_partial and old is not None and not old.page_complete:
            return None
        return old

    async def save_cursor(self, cursor):
        old = await self._load_strict(cursor.source, cursor.account_id, cursor.income_type,
                                      cursor.symbol, cursor.window_start_ms)
        try:
            if old is not None and old.page_complete and old.request_status == 'ok':
                transient = getattr(cursor, '_known_transient_request_failure', False)
                page_budget = cursor.request_status == 'partial'
                shorter_success = (cursor.page_complete and cursor.request_status == 'ok'
                    and cursor.covered_until_ms is not None and old.covered_until_ms is not None
                    and old.covered_until_ms >= cursor.covered_until_ms)
                if not self.write_failed and (transient or page_budget or shorter_success):
                    return
            await self.sink.save_cursor(cursor)
        finally:
            self.write_failed = False


class CollectorExporter(ExecutionFactExporter):
    """Tag only recognized deferrals and transport/ban failures, never generic parser errors."""
    async def _try_fetch_page(self, api_call_coro, **kwargs):
        import aiohttp
        from shared.binance_api import BinanceAPIError
        from shared.egress_budget import Deferred
        transient = False
        async def request():
            nonlocal transient
            try:
                return await api_call_coro
            except (Deferred, asyncio.TimeoutError, aiohttp.ClientConnectionError):
                transient = True
                raise
            except BinanceAPIError as exc:
                transient = exc.code in (-1003, -1001)
                raise
        result = await super()._try_fetch_page(request(), **kwargs)
        if transient and not isinstance(result, list):
            result._known_transient_request_failure = True
        return result


class MonthlyCollectorExporter(CollectorExporter):
    """One lease per complete stream window, including all pages and cursor writes."""

    stream_timeout = 25

    def __init__(self, *, writer_db, **kwargs):
        super().__init__(**kwargs)
        self.writer_db = writer_db
        self.capacity_wait_seconds = 90

    async def _pace_monthly_read(self, endpoint):
        """Estimate background cost before taking the writer lease, without a debit.

        Never retry a dispatched request. The normal API client still performs
        mandatory admission, including when this optional wait is exhausted.
        """
        from shared import egress_budget as budget
        if budget.ENV not in os.environ or self.capacity_wait_seconds <= 0:
            return
        cost = budget.weight(endpoint, scoped=endpoint == 'userTrades')
        for _ in range(15):
            try:
                await budget._admission(cost, priority=False, check_only=True)
                return
            except budget._Capacity:
                if self.capacity_wait_seconds <= 0:
                    return
                self.capacity_wait_seconds -= 2
                await asyncio.sleep(2)
            except budget.Deferred:
                # No speculative waits during a ban, storage or clock failure.
                # Let the client's normal admission report the result.
                return

    async def _leased(self, operation, *args, **kwargs):
        async with collector_writer_lock(self.writer_db, self.account_id, wait_seconds=30):
            # A continuous writer may have advanced this stream between leases.
            self._cursor_store.clear()
            # Abort the job on timeout. Never resume with a partially written sink.
            return await asyncio.wait_for(operation(*args, **kwargs), self.stream_timeout)

    async def export_income(self, *args, **kwargs):
        await self._pace_monthly_read("income")
        return await self._leased(super().export_income, *args, **kwargs)

    async def export_fills(self, *args, **kwargs):
        await self._pace_monthly_read("userTrades")
        return await self._leased(super().export_fills, *args, **kwargs)


def _windows(start_ms: int, end_ms: int):
    if start_ms < 0 or start_ms > end_ms:
        raise ValueError("采集窗口无效")
    if start_ms == end_ms:
        yield start_ms, end_ms
        return
    left = start_ms
    while left < end_ms:
        right = min(left + MAX_CHUNK_MS, end_ms)
        yield left, right
        left = right


async def collect_window(
    exporter, db, start_ms: int, end_ms: int, *, pause_seconds: float = 0.5,
) -> dict:
    """按币安合约的七天成交查询上限分窗，返回明确的覆盖状态。"""
    if pause_seconds < 0:
        raise ValueError("pause_seconds 不能为负数")
    windows = list(_windows(start_ms, end_ms))
    start_local = datetime.fromtimestamp(start_ms / 1000, BEIJING).replace(tzinfo=None)
    end_local = datetime.fromtimestamp((end_ms + 1) / 1000, BEIJING).replace(tzinfo=None)
    rows = await db.fetch_all(_SYMBOL_SQL, start_local, end_local, exporter.account_id)
    symbols = {str(row["symbol"]) for row in rows if row.get("symbol")}
    gaps: list[str] = []
    income_count = 0
    fill_count = 0
    backfill_windows = 0

    for left, right in windows:
        for kind, income_left in income_windows(left,right+1):
            result = await exporter.export_income(income_left, right, income_type=kind)
            income_count += len(result.records)
            symbols.update(str(row.symbol) for row in result.records if row.symbol)
            if result.errors or not result.page_complete:
                gaps.append(f"income:{kind}:{left}-{right}")
            if pause_seconds:
                await asyncio.sleep(pause_seconds)

    # 已完成的收入游标会让重试返回空 records；仍需回查持久化收入的币种，
    # 否则首次成交采集失败的收入独有币种会在重试时被误判为完成。
    stored_income_symbols = await db.fetch_all(
        _INCOME_SYMBOL_SQL, exporter.account_id,
        datetime.fromtimestamp(start_ms / 1000, timezone.utc),
        datetime.fromtimestamp((end_ms + 1) / 1000, timezone.utc),
    )
    symbols.update(str(row["symbol"]) for row in stored_income_symbols if row.get("symbol"))

    for symbol in sorted(symbols):
        for left, right in windows:
            result = await exporter.export_fills(symbol, left, right)
            fill_count += len(result.records)
            if result.errors or not result.page_complete:
                gaps.append(f"fills:{symbol}:{left}-{right}")
            if pause_seconds:
                await asyncio.sleep(pause_seconds)


    # Keep historical catch-up separate from the live window. A slow or
    # unavailable historical page must not stop ongoing fact collection.
    backfill_gaps = []
    cutover = account_cutover_ms(exporter.account_id)
    if (getattr(getattr(exporter, 'api_client', None), 'use_unified_account', True) is False
            and cutover is not None and cutover < start_ms):
        candidates = set(symbols)
        t0 = datetime.fromtimestamp(cutover/1000, timezone.utc)
        t1 = datetime.fromtimestamp((end_ms+1)/1000, timezone.utc)
        for sql in (_INCOME_SYMBOL_SQL, _HISTORICAL_FILL_SYMBOL_SQL):
            historical = await db.fetch_all(sql, exporter.account_id, t0, t1)
            candidates.update(str(row['symbol']) for row in historical if row.get('symbol'))
        pending = []
        for symbol in sorted(candidates):
            left = await _monthly_frontier(db, exporter.account_id, symbol, cutover, start_ms)
            if left < start_ms:
                pending.append((symbol,left))
        # Rotate only the pending set: a permanently unavailable old symbol
        # cannot consume every hourly run's finite historical read budget.
        if pending:
            offset = (end_ms//3_600_000) % len(pending)
            pending = pending[offset:]+pending[:offset]
        for symbol, left in pending:
            while left < start_ms and backfill_windows < MAX_BACKFILL_WINDOWS:
                right = min(left+MAX_CHUNK_MS, start_ms)
                result = await exporter.export_fills(symbol, left, right)
                backfill_windows += 1
                fill_count += len(result.records)
                if result.errors or not result.page_complete:
                    backfill_gaps.append(f"backfill_error:{symbol}:{left}-{right}")
                    break
                left = right
                if pause_seconds:
                    await asyncio.sleep(pause_seconds)
            if left < start_ms:
                backfill_gaps.append(f"backfill_remaining:{symbol}:{left}-{start_ms}")

    return {
        "account_id": exporter.account_id,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "income_events_observed": income_count,
        "fill_events_observed": fill_count,
        "backfill_windows": backfill_windows,
        "symbol_count": len(symbols),
        "live_window_complete": not gaps,
        "complete": not gaps and not backfill_gaps,
        "gaps": gaps+backfill_gaps,
    }


async def _run(args) -> int:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if (args.start_ms is None) != (args.end_ms is None):
        raise ValueError("必须同时提供 --start-ms 和 --end-ms")
    if args.start_ms is None:
        if args.days <= 0:
            raise ValueError("--days 必须大于零")
        start_ms, end_ms = now_ms - args.days * 24 * 60 * 60 * 1000, now_ms
    else:
        start_ms, end_ms = args.start_ms, args.end_ms
        if end_ms > now_ms:
            raise ValueError("窗口终点不能位于未来")
    if os.environ.get("EXECUTION_FACTS_DB_WRITE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise RuntimeError("持续采集要求 EXECUTION_FACTS_DB_WRITE=true")

    sink, db = await _maybe_open_sink()
    client = None
    try:
        client, code = _build_client_from_env(read_only=True)
        if client is None:
            raise RuntimeError(f"币安客户端初始化失败，exit={code}")
        exporter = MonthlyCollectorExporter(
            writer_db=db,
            account_id=args.account_id, api_client=client, sink=CoveragePreservingSink(sink, replay_partial=False),
            page_limit=args.page_limit, refresh_completed=True,
        )
        expected_account = os.environ.get("TRADE_ACCOUNT_ID", "default")
        if not expected_account.strip() or args.account_id != expected_account:
            raise ValueError("采集账户必须与签名配置 TRADE_ACCOUNT_ID 一致")
        cutover = account_cutover_ms(args.account_id)
        recovery_pin = await verify_collector_ledger(client, db, args.account_id, cutover, now_ms)
        requested = (start_ms, end_ms)
        start_ms, end_ms = collection_window(start_ms, end_ms, client.use_unified_account, cutover)
        if requested != (start_ms, end_ms) and args.start_ms is not None:
            raise ValueError("显式采集窗口跨越账户模式切点，请分两段采集")
        report = await collect_window(
            exporter, db, start_ms, end_ms, pause_seconds=args.pause_seconds,
        )
        report.update(account_mode="pm" if client.use_unified_account else "classic", cutover_ms=cutover)
        if recovery_pin:
            report["collector_recovery_sha256"] = recovery_pin
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report.get("live_window_complete", report["complete"]) else 2
    finally:
        if client is not None:
            await client.close()
        await _maybe_close_sink(db)


def main() -> None:
    parser = argparse.ArgumentParser(description="采集合约账户收入和成交事实，不改策略交易记录")
    parser.add_argument("--start-ms", type=int)
    parser.add_argument("--end-ms", type=int)
    parser.add_argument("--days", type=int, default=2)
    parser.add_argument("--account-id", default=os.environ.get("TRADE_ACCOUNT_ID", "default"))
    parser.add_argument("--page-limit", type=int, default=1000)
    parser.add_argument("--pause-seconds", type=float, default=0.5)
    args = parser.parse_args()
    try:
        code = asyncio.run(_run(args))
    except (RuntimeError, ValueError) as exc:
        parser.exit(1, f"采集失败：{exc}\n")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
