"""Single-writer native fact collector: bounded incremental 30-second cycles.

This replaces the hourly process, never runs alongside uncoordinated old host
jobs. Old CLI shares the same advisory lock. No fabricated cursor, dropped dormant
symbol, or relaxed coverage gate. Existing native API client honors transport
cooldowns; this process is not a distributed IP budget controller.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import time

from scripts.collect_execution_facts import (
    BEIJING, CoveragePreservingSink, collector_writer_lock,
    CollectorExporter, _build_client_from_env, _maybe_open_sink, _maybe_close_sink,
)
from shared.accounting.account_cutover import (
    account_cutover_ms, coverage_watermark, INCOME_SOURCES, FILL_SOURCES,
)
from shared.accounting.collector_recovery import verify_collector_ledger
from shared.accounting.economic_ledger import income_windows
from shared.accounting.equity_bridge import signed_spot_uid_sha256
from shared.binance_account_mode import verify_trading_mode

_CURSOR_SQL = '''SELECT source,account_id,income_type,symbol,window_start_ms,
    covered_until_ms,page_complete,request_status FROM trading.execution_fact_cursor
    WHERE account_id=$1 AND covered_until_ms >= $2'''
_INCOME_SYMBOL_SQL = """SELECT DISTINCT symbol FROM trading.execution_fact_income
    WHERE account_id=$1 AND event_time_utc >= $2 AND event_time_utc <= $3"""
_FILL_SYMBOL_SQL = """SELECT DISTINCT symbol FROM trading.execution_fact_fill
    WHERE account_id=$1 AND trade_time_utc >= $2 AND trade_time_utc <= $3"""
_TRADE_SYMBOL_SQL = """SELECT DISTINCT symbol FROM trading.trade_records
    WHERE (account_id=$1 OR account_id IS NULL) AND executed_at >= $2 AND executed_at <= $3"""


async def _symbols(db, account, start, target):
    left, right = (datetime.fromtimestamp(t/1000, timezone.utc) for t in (start, target))
    # DatabaseManager deliberately rejects SQL UNION. Keep all source scopes,
    # pass each parameterized read through its real guard, then merge in Python.
    symbols = set()
    queries = ((_INCOME_SYMBOL_SQL, left, right), (_FILL_SYMBOL_SQL, left, right),
               (_TRADE_SYMBOL_SQL, left.astimezone(BEIJING).replace(tzinfo=None),
                right.astimezone(BEIJING).replace(tzinfo=None)))
    for sql, lower, upper in queries:
        rows = await db.fetch_all(sql, account, lower, upper)
        symbols.update(str(row['symbol']) for row in rows if row.get('symbol'))
    return sorted(symbols)


def _streams(cutover, target, symbols):
    return [(kind, None, left) for kind,left in income_windows(cutover,target)] + [
        (None,symbol,cutover) for symbol in symbols]


def _frontier(rows, account, stream, target):
    kind,symbol,start=stream
    return coverage_watermark(rows,account,start,target,
        INCOME_SOURCES if kind else FILL_SOURCES,kind,symbol)


async def _frontiers(db, account, cutover, target, streams):
    """Fold ordered classic intervals, retaining at most one batch per snapshot."""
    boundary = account_cutover_ms(account)
    if (boundary is None or cutover < boundary or any(s[2] < boundary for s in streams)
            or not callable(getattr(type(db), 'consume_readonly', None))):
        rows = await db.fetch_all(_CURSOR_SQL, account, cutover)
        return {s: _frontier(rows, account, s, target) for s in streams}

    # Earlier PM intervals (including archive) are capped at the cutover.
    # Follow the existing unique index. Each stream has a single classic source.
    query = _CURSOR_SQL + """
        ORDER BY source, account_id, income_type, symbol, window_start_ms"""
    keys = {(kind, symbol): (kind, symbol, start) for kind, symbol, start in streams}
    result = {s: s[2] for s in streams}
    previous = {}
    batches = {}
    count = 0

    def flush():
        nonlocal count
        for stream, rows in batches.items():
            kind, symbol, _ = stream
            result[stream] = _frontier(rows, account, (kind, symbol, result[stream]), target)
        batches.clear()
        count = 0

    def consume(row):
        nonlocal count
        stream = keys.get((row['income_type'], row['symbol']))
        if stream is None or row['account_id'] != account:
            return
        sources = INCOME_SOURCES if stream[0] else FILL_SOURCES
        if row['source'] != sources[1]:
            return
        left = int(row['window_start_ms'])
        if stream in previous and left < previous[stream]:
            raise ValueError('continuous_cursor_order')
        previous[stream] = left
        batches.setdefault(stream, []).append(row)
        count += 1
        if count >= 512:
            flush()

    await db.consume_readonly(query, account, cutover, consume=consume)
    flush()
    return result


def next_tick(previous, now, period):
    return previous + max(1, math.floor((now-previous)/period)+1)*period


async def collect_cycle(exporter, db, *, cutover_ms, target_ms, overlap_ms=60000,
                        max_window_ms=604799999, rotation=0, cycle_seconds=25,
                        stream_seconds=8, window_limits=None):
    """Advance each stream from its real prefix, including inactive symbols."""
    if not 0 < cutover_ms < target_ms or not 0 <= overlap_ms < max_window_ms:
        raise ValueError('continuous_window_invalid')
    if min(cycle_seconds,stream_seconds) <= 0:
        raise ValueError('continuous_deadline_invalid')
    account=exporter.account_id
    started=time.monotonic(); deadline=started+cycle_seconds
    symbols=await _symbols(db,account,cutover_ms,target_ms)
    streams=_streams(cutover_ms,target_ms,symbols)
    before = await _frontiers(db, account, cutover_ms, target_ms, streams)
    offset=rotation%len(streams)
    ordered=streams[offset:]+streams[:offset]
    attempts=[]
    for stream in ordered:
        remaining=deadline-time.monotonic()
        if remaining<=0: break
        kind,symbol,start=stream
        frontier=before[stream]
        retention_floor=target_ms-89*86400000
        if frontier < retention_floor:
            attempts.append(dict(income_type=kind,symbol=symbol,complete=False,
                previous_covered_until_ms=frontier,error_type='NativeRetentionGap'))
            continue
        left=max(start,frontier-overlap_ms)
        cap=(window_limits or {}).get((kind,symbol),max_window_ms)
        # Backfill must make progress beyond the overlap even with a small cap.
        left=max(start,retention_floor,frontier-min(overlap_ms,max(0,cap//2)))
        right=min(target_ms,left+cap)
        if frontier>=target_ms:
            continue
        attempt=dict(income_type=kind,symbol=symbol,previous_covered_until_ms=frontier,
                     start_ms=left,end_ms=right)
        tick=time.monotonic()
        try:
            # A narrowed retry cannot inherit a larger partial window's fromId.
            getattr(exporter, '_cursor_store', {}).clear()
            operation=(exporter.export_income(left,right,income_type=kind) if kind else
                       exporter.export_fills(symbol,left,right))
            result=await asyncio.wait_for(operation,timeout=min(stream_seconds,remaining))
            attempt.update(complete=result.page_complete and not result.errors,
                           row_count=len(result.records),error_count=len(result.errors))
            if result.errors: attempt['error_type']='ExportErrors'
            if (not result.page_complete and
                    (not result.errors or getattr(getattr(result,'cursor',None),'request_status',None)=='partial')):
                attempt['error_type']='IncompletePageBudget'
        except Exception as exc:
            attempt.update(complete=False,error_type=type(exc).__name__)
        attempt['duration_ms']=round((time.monotonic()-tick)*1000)
        attempts.append(attempt)
    # New symbols discovered by this cycle's income must be in the health gate,
    # even when the remaining deadline leaves their fill collection to next tick.
    symbols=await _symbols(db,account,cutover_ms,target_ms)
    current = _streams(cutover_ms, target_ms, symbols)
    after = await _frontiers(db, account, cutover_ms, target_ms, current)
    statuses=[]
    for stream in current:
        kind,symbol,left=stream
        frontier=after[stream]
        statuses.append(dict(income_type=kind,symbol=symbol,covered_until_ms=frontier,
                             lag_ms=target_ms-frontier))
    common=min(r['covered_until_ms'] for r in statuses)
    return dict(account_id=account,account_mode='classic',target_ms=target_ms,
        observed_at_ms=int(time.time()*1000),common_covered_until_ms=common,
        complete=common>=target_ms and all(r['complete'] for r in attempts),
        required_symbols=symbols,streams=statuses,attempts=attempts,
        cycle_duration_ms=round((time.monotonic()-started)*1000),
        next_rotation=rotation+max(1,len(attempts)))


def write_health(path, report):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',prefix='.health-',delete=False) as handle:
        temporary=Path(handle.name)
        try:
            json.dump(report,handle,sort_keys=True,allow_nan=False)
            handle.flush();os.fsync(handle.fileno())
            os.replace(temporary,path)
        finally:
            temporary.unlink(missing_ok=True)


def healthy(path, now_ms=None):
    try:
        row=json.loads(Path(path).read_text())
        now_ms=int(time.time()*1000) if now_ms is None else now_ms
        return (isinstance(row, dict) and row.get('complete') is True and type(row.get('observed_at_ms')) is int
                and 0<=now_ms-row['observed_at_ms']<=90000
                and type(row.get('common_covered_until_ms')) is int
                and 0<=now_ms-row['common_covered_until_ms']<=120000)
    except (OSError,ValueError,TypeError):
        return False


def collection_failure(account, exc, now_ms, path, streak):
    busy = isinstance(exc, RuntimeError) and str(exc) == 'execution_facts_writer_busy'
    report = dict(account_id=account, complete=False, observed_at_ms=now_ms,
                  error_type=type(exc).__name__, deferred=busy, level='error')
    if busy:
        report.update(reason='execution_facts_writer_busy', consecutive_deferrals=streak)
        if streak == 1 and healthy(path, now_ms):
            report['level'] = 'warning'
    return report


async def collect_tick(db, exporter, args, cutover, rotation, limits):
    """Wait at most one monthly writer pass. Never reserve API weight while waiting."""
    from shared.egress_budget import continuous_facts
    account = exporter.account_id
    started = time.monotonic()
    # Normal cadence 30s, reads <=25s. Reserve 30s of the 120s freshness
    # horizon for scheduler jitter and release. No catch-up burst on overrun.
    wait = max(0, min(35, 90 - args.interval_seconds - args.cycle_seconds))
    async with collector_writer_lock(db, account, wait_seconds=wait):
        waited = int((time.monotonic() - started) * 1000)
        with continuous_facts(account):
            report = await asyncio.wait_for(collect_cycle(
                exporter, db, cutover_ms=cutover, target_ms=int(time.time()*1000)-1000,
                overlap_ms=args.overlap_ms, max_window_ms=args.max_window_ms, rotation=rotation,
                cycle_seconds=args.cycle_seconds, stream_seconds=args.stream_seconds,
                window_limits=limits), timeout=args.cycle_seconds)
    report['writer_wait_ms'] = waited
    return report


async def _verify_startup_identity(client, db, account, cutover, health_path):
    """启动身份核验遇到共享出口预算让路时保持存活并重试，不因瞬时拥塞崩溃退出。"""
    from shared.egress_budget import Deferred, continuous_facts
    delay = 1.0
    while True:
        try:
            with continuous_facts(account):
                await verify_trading_mode(client)
                uid=await signed_spot_uid_sha256(client,require_classic_trading=True)
                if not isinstance(uid,str) or len(uid)!=64:
                    raise ValueError('continuous_uid_invalid')
                pin=await verify_collector_ledger(client,db,account,cutover,int(time.time()*1000))
            return uid, pin
        except Deferred:
            write_health(health_path, dict(complete=False, status='STARTING',
                observed_at_ms=int(time.time()*1000), reason='egress_budget_wait'))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)


async def _run(args):
    # A previous process's recent report cannot certify this process before its
    # configuration, database and signed identity have been verified. This is
    # synchronous and precedes every validation/await in the runtime entrypoint.
    write_health(args.health_path, dict(complete=False, status='STARTING',
        observed_at_ms=int(time.time()*1000)))
    if os.environ.get('EXECUTION_FACTS_DB_WRITE','').lower() not in {'true','1','yes','on'}:
        raise RuntimeError('continuous_db_write_required')
    account=os.environ.get('TRADE_ACCOUNT_ID','default')
    cutover=account_cutover_ms(account)
    if not account.strip() or cutover is None:
        raise ValueError('continuous_classic_cutover_required')
    sink,db=await _maybe_open_sink();client=None
    try:
        client,code=_build_client_from_env(read_only=True)
        if client is None or code or client.use_unified_account or client.testnet:
            raise ValueError('continuous_classic_readonly_client_required')
        async with collector_writer_lock(db,account,wait_seconds=30):
            uid,pin=await _verify_startup_identity(client,db,account,cutover,args.health_path)
        exporter=CollectorExporter(account_id=account,api_client=client,
            sink=CoveragePreservingSink(sink,replay_partial=False),refresh_completed=True,
            page_limit=1000,max_pages=args.max_pages)
        rotation=0;scheduled=time.monotonic();limits={}
        deferrals = 0
        while True:
            deferred=False
            try:
                report = await collect_tick(db, exporter, args, cutover, rotation, limits)
                rotation=report.pop('next_rotation')
                for attempt in report['attempts']:
                    if attempt.get('error_type')=='IncompletePageBudget':
                        key=(attempt['income_type'],attempt['symbol'])
                        limits[key]=max(1000,(attempt['end_ms']-attempt['start_ms'])//2)
                report.update(uid_sha256=uid,collector_recovery_sha256=pin)
                from shared.evidence_tap import trades
                trades(report)
            except Exception as exc:
                rotation+=1
                report = collection_failure(account, exc, int(time.time()*1000),
                                            args.health_path, deferrals + 1)
                deferred = report['deferred']
            if deferred:
                deferrals += 1
            else:
                deferrals = 0
                write_health(args.health_path,report)
            print(json.dumps(report,sort_keys=True),flush=True)
            if args.once:return 0 if report['complete'] else 2
            scheduled=next_tick(scheduled,time.monotonic(),args.interval_seconds)
            await asyncio.sleep(max(0,scheduled-time.monotonic()))
    finally:
        if client is not None:await client.close()
        await _maybe_close_sink(db)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interval-seconds',type=float,default=30)
    parser.add_argument('--cycle-seconds',type=float,default=25)
    parser.add_argument('--stream-seconds',type=float,default=8)
    parser.add_argument('--max-pages',type=int,default=2)
    parser.add_argument('--max-window-ms',type=int,default=604799999)
    parser.add_argument('--overlap-ms',type=int,default=60000)
    parser.add_argument('--health-path',default='/app/logs/execution-facts-health.json')
    parser.add_argument('--healthcheck',action='store_true')
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    if args.healthcheck:raise SystemExit(0 if healthy(args.health_path) else 1)
    if (args.interval_seconds<=0 or args.cycle_seconds<=0 or args.stream_seconds<=0
            or args.max_pages<1 or not 0<=args.overlap_ms<args.max_window_ms<=604799999):
        parser.error('invalid continuous collector bounds')
    raise SystemExit(asyncio.run(_run(args)))


if __name__=='__main__':main()
