"""Append proven classic income owners without requiring unavailable PM NAV.

Historical acceptance supplies only the authenticated classic flat boundary.
Every income/fill interval used here still needs complete native collection.
Unknown owners remain unknown; no trading endpoint or policy mutation is used.
"""
from __future__ import annotations
from datetime import datetime, timezone
import asyncio
import os
import time

from shared.readonly_client import ReadOnlyBinanceClient
from shared.accounting.account_cutover import FILL_SOURCES, INCOME_SOURCES, account_cutover_ms
from shared.accounting.history_tolerance import read_history_acceptance
from shared.accounting.equity_bridge import signed_spot_uid_sha256
from shared.accounting.economic_ledger import coverage_gaps
from shared.accounting.income_integrity import income_account_lock, require_income_integrity
from scripts.audit_algo_attribution import _fetch_links, _CLASSIC_CONDITIONS
from scripts.reconcile_income_attribution import (
    verified_fact_cutoff, verified_position_at_cutoff, build_replay_by_symbol,
    snapshot_planner, plan_reconciliation, apply_plan, _INCOME_SQL, _TRADE_SQL, _MANUAL_SQL,
    _EXISTING_SQL, _CURSOR_SQL,
)


from .risk_memory import materialize, pressure, ReplayPressure


class ClassicAttributionBlocked(ValueError):
    pass


def _symbols(data):
    return sorted({r['symbol'] for rows in (data['incomes'],data['fills'])
                   for r in rows if r.get('symbol')})


def _replay(acceptance, end, data, quantities, links):
    """Recompute all ownership from the transaction's current immutable facts."""
    account, start = acceptance.account_id, acceptance.classic_flat_at
    symbols = _symbols(data)
    if set(quantities) != set(symbols):
        raise ClassicAttributionBlocked('classic_position_scope_changed')
    gaps = coverage_gaps(data['cursors'],account,int(start.timestamp()*1000),
                         int(end.timestamp()*1000),set(symbols))
    if gaps:
        raise ClassicAttributionBlocked('classic_native_coverage_incomplete')
    if any(not start < f['trade_time_utc'] < end for f in data['fills']):
        raise ClassicAttributionBlocked('classic_flat_boundary_collision')
    baselines={symbol:dict(account_id=account,symbol=symbol,flat_at=start,exchange_qty=0)
               for symbol in symbols}
    replay=build_replay_by_symbol(account,baselines,data['fills'],data['trades'],links,
        data['conditions'],quantities,end,{symbol:True for symbol in symbols})
    return replay


def classic_plan(acceptance, end, data, quantities, links):
    replay = _replay(acceptance, end, data, quantities, links)
    plan=plan_reconciliation(data['incomes'],data['fills'],data['trades'],links,
        data['conditions'],data['manual'],data['existing'],replay)
    return _finish(plan, replay, data)


def _finish(plan, replay, data):
    if plan['conflicts']:
        raise ClassicAttributionBlocked('classic_income_owner_conflict')
    for (account, symbol), result in replay.items():
        if not result.verified and not any(r.get('symbol')==symbol for r in plan['rejected']):
            plan['rejected'].append({'account_id':account,'symbol':symbol,
                                     'reason':result.reason,'scope':'position_replay'})
    # A fresh independent order proof may add source IDs to an existing proof.
    # Preserve the original immutable proof when its identity and owner agree.
    owners={(r['account_id'],r['symbol'],str(r['order_id'])):r for r in data['owners']}
    new=[]
    for row in plan['order_rows']:
        old=owners.get((row['account_id'],row['symbol'],str(row['order_id'])))
        if old and old['strategy'] != row['strategy']:
            raise ClassicAttributionBlocked('classic_order_owner_conflict')
        if not old:new.append(row)
    plan['order_rows']=new
    return plan


def _scope_sql(source, field):
    if field not in ('event_time_utc','trade_time_utc'):
        raise ValueError('unexpected fact timestamp')
    return (f'SELECT symbol,min({field}) AS {field} FROM ({source}) AS scope '
            "WHERE symbol IS NOT NULL AND symbol <> '' GROUP BY symbol")


async def _facts(connection, account, start, end, *, preliminary=False, income_scope=False):
    income_sql = _INCOME_SQL
    fill_sql = '''SELECT account_id,symbol,trade_id,
        order_id,side,qty,commission,commission_asset,realized_pnl,trade_time_utc
        FROM trading.execution_fact_fill WHERE account_id=$1
        AND trade_time_utc >= $2 AND trade_time_utc < $3'''
    if preliminary or income_scope:
        income_sql = _scope_sql(income_sql,'event_time_utc')
    if preliminary:
        fill_sql = _scope_sql(fill_sql,'trade_time_utc')
    incomes=await materialize(connection,income_sql,account,start,end,
                              first_time='event_time_utc' if preliminary else None)
    fills=await materialize(connection,fill_sql,account,start,end,
                            first_time='trade_time_utc' if preliminary else None)
    symbols = _symbols(dict(incomes=incomes, fills=fills))
    left, right = int(start.timestamp()*1000), int(end.timestamp()*1000)
    cutover = account_cutover_ms(account)
    classic = cutover is not None and left >= cutover
    cursors = []
    tails = {}
    # Both callers own a transaction. Recompute the scope in each snapshot.
    # NULL covers income streams even when there are no active symbols.
    sql = _CURSOR_SQL + """
        AND (symbol IS NULL OR symbol = ANY($4::text[]))
        ORDER BY window_start_ms"""
    limited=os.getenv("AI_RISK_OWNER")=="worker"
    ordinal=0
    async for row in connection.cursor(sql, account, left, right, symbols, prefetch=2048):
        ordinal+=1
        if limited and ordinal%256==0 and pressure():
            raise ReplayPressure('coverage_memory_pressure')
        start_ms, end_ms = row['window_start_ms'], row['covered_until_ms']
        if (not classic or row['source'] not in (INCOME_SOURCES[1], FILL_SOURCES[1])
                or row['page_complete'] is not True or row['request_status'] != 'ok'
                or end_ms < start_ms):
            cursors.append(dict(row))
            continue
        # Only these two coverage checks consume the cursors. Preserve every
        # gap, including 1 ms. Never join different income types or sources.
        key = (row['account_id'], row['source'], row['income_type'], row['symbol'])
        last = tails.get(key)
        if last is not None and start_ms <= last['covered_until_ms']:
            last['covered_until_ms'] = max(last['covered_until_ms'], end_ms)
        else:
            tails[key] = dict(row)
            cursors.append(tails[key])
    return dict(incomes=incomes,fills=fills,cursors=cursors)


class AttributionReadTimeout(TimeoutError):
    """Only a signed read timed out. No ownership write has started."""


async def _bounded_read(deadline, stage, call, *args, **kwargs):
    if deadline is None:
        return await call(*args, **kwargs)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AttributionReadTimeout(stage)
    try:
        return await asyncio.wait_for(call(*args, **kwargs), timeout=remaining)
    except asyncio.TimeoutError as exc:
        raise AttributionReadTimeout(stage) from exc


async def _read_link_batches(client, symbols, start_ms, end_ms, batch_windows):
    if not batch_windows:
        return await _fetch_links(client, symbols, start_ms, end_ms)
    from shared.egress_budget import check_link_batch
    links = []
    for symbol in symbols:
        await check_link_batch(batch_windows)
        links.extend(await _fetch_links(client, [symbol], start_ms, end_ms))
    return links


async def reconcile_classic_attribution(db, client, acceptance=None, *, read_deadline=None):
    """Verify external positions, then re-read/replay/write in SERIALIZABLE.

    ``acceptance`` may pin a caller's revision; it is never trusted instead of
    rereading the administrator receipt. Any API failure aborts without writes.
    """
    if (not isinstance(client,ReadOnlyBinanceClient) or client.use_unified_account
            or client.testnet or client.base_url.rstrip('/')!='https://fapi.binance.com'):
        raise ClassicAttributionBlocked('classic_readonly_production_client_required')
    account=os.environ.get('TRADE_ACCOUNT_ID','default')
    uid = await _bounded_read(read_deadline, 'uid', signed_spot_uid_sha256, client,
                              require_classic_trading=True)
    policy=await read_history_acceptance(db,account,expected_uid=uid)
    if policy is None:
        return dict(status='NOT_ENABLED',ready=False,pending=['classic_history_acceptance_missing'],reason='classic_history_acceptance_missing')
    if acceptance is not None and acceptance.receipt_sha256!=policy.receipt_sha256:
        raise ClassicAttributionBlocked('classic_acceptance_changed')
    start=policy.classic_flat_at
    target_ms=int(time.time()*1000)-1000
    target=datetime.fromtimestamp(target_ms/1000,timezone.utc)
    async with db.pool.acquire() as connection:
        # Wait for any in-flight income writer before taking the snapshot.
        async with income_account_lock(connection,account):
            async with connection.transaction(isolation='repeatable_read',readonly=True):
                await require_income_integrity(connection,account)
                preliminary=await _facts(connection,account,start,target,
                    **({'preliminary':True} if os.getenv('AI_RISK_OWNER')=='worker' else {}))
    symbols=_symbols(preliminary)
    end_ms=verified_fact_cutoff(preliminary['cursors'],account,
        int(start.timestamp()*1000),target_ms,symbols)
    if end_ms<=int(start.timestamp()*1000) or target_ms-end_ms>120000:
        return dict(status='BLOCKED_DATA',ready=False,pending=['classic_native_watermark_stale'],reason='classic_native_watermark_stale',end_ms=end_ms,coverage_end_ms=end_ms)
    end=datetime.fromtimestamp(end_ms/1000,timezone.utc)
    # Restrict symbols to those actually present before the common cutoff.
    scoped={key:[r for r in preliminary[key] if r['event_time_utc' if key=='incomes' else 'trade_time_utc']<end]
            for key in ('incomes','fills')}
    symbols=_symbols(scoped)
    del preliminary, scoped
    from shared.egress_budget import attribution_active, plan_attribution_window
    batch_windows = 0
    if symbols and attribution_active():
        from scripts.audit_algo_attribution import MAX_ALGO_WINDOW_MS
        span_ms = end_ms - int(start.timestamp()*1000)
        windows = (span_ms + MAX_ALGO_WINDOW_MS - 1) // MAX_ALGO_WINDOW_MS
        batch_windows = await _bounded_read(read_deadline, 'window_budget', plan_attribution_window, len(symbols), windows)
    quantities={}; proofs={}
    for symbol in symbols:
        quantity, reason, proof = await _bounded_read(
            read_deadline, 'positions', verified_position_at_cutoff, client, symbol, end_ms)
        if reason:
            return dict(status='BLOCKED_DATA',ready=False,pending=[reason],reason=reason,symbol=symbol,end_ms=end_ms,coverage_end_ms=end_ms)
        quantities[symbol]=quantity;proofs[symbol]=proof
    links = await _bounded_read(read_deadline, 'links', _read_link_batches, client, symbols,
                                int(start.timestamp()*1000), end_ms, batch_windows) if symbols else []
    if read_deadline is not None and time.monotonic() >= read_deadline:
        raise AttributionReadTimeout('before_replay')
    links=[dict(row,account_id=account) for row in links]
    async with db.pool.acquire() as connection:
        async with income_account_lock(connection,account):
            async with connection.transaction(isolation='serializable'):
                await require_income_integrity(connection,account)
                current=await read_history_acceptance(connection,account,expected_uid=uid)
                if current is None or current.receipt_sha256!=policy.receipt_sha256:
                    raise ClassicAttributionBlocked('classic_acceptance_changed')
                stream = os.getenv('AI_RISK_OWNER') == 'worker'
                data=await _facts(connection,account,start,end,**({'income_scope':True} if stream else {}))
                if _symbols(data)!=symbols:
                    raise ClassicAttributionBlocked('classic_fact_scope_changed')
                data['trades']=await materialize(connection,_TRADE_SQL,account,symbols)
                data['conditions']=await materialize(connection,_CLASSIC_CONDITIONS,account,symbols,
                    policy.payload['classic_cutover_ms'])
                data['owners']=await materialize(connection,'SELECT * FROM trading.order_strategy_evidence WHERE account_id=$1 AND symbol=ANY($2::text[])',account,symbols)
                if os.getenv('AI_RISK_OWNER')=='worker' and pressure():
                    raise ReplayPressure('plan_memory_pressure')
                if stream:
                    plan,result=await stream_plan(connection,policy,end,data,quantities,links,proofs)
                else:
                    data['manual']=await materialize(connection,_MANUAL_SQL,account,start,end)
                    data['existing']=await materialize(connection,_EXISTING_SQL,account,start,end)
                    plan=classic_plan(policy,end,data,quantities,links)
                    for row in plan['derived_rows']:
                        if row['method']=='verified_position_interval':
                            row['evidence']['classic_history_acceptance']={
                                'receipt_sha256':policy.receipt_sha256,
                                'flat_evidence_sha256':policy.classic_flat_evidence_sha256,
                                'position_at_cutoff':proofs[row['symbol']]}
                    result=await apply_plan(connection,plan,coverage_complete=True)
    return dict(status='PARTIAL' if plan['rejected'] else 'VERIFIED',account_id=account,
        ready=not plan['rejected'],pending=plan['rejected'],coverage_end_ms=end_ms,
        end_ms=end_ms,receipt_sha256=policy.receipt_sha256,write_result=result,
        rejected=plan['rejected'],position_proofs=proofs,raw_facts_mutated=False)


# A single snapshot includes late arrivals and corrections anywhere in the window.
# Join by immutable source key, never by a high-water timestamp alone.
_STREAM = f"""
SELECT i.*, m.strategy AS m_strategy, m.symbol AS m_symbol, m.income AS m_income,
       m.asset AS m_asset, m.event_time_utc AS m_event_time_utc,
       e.strategy AS e_strategy, e.symbol AS e_symbol, e.income AS e_income,
       e.asset AS e_asset, e.event_time_utc AS e_event_time_utc,
       e.method AS e_method, e.algorithm_version AS e_algorithm_version,
       CASE WHEN e.method <> 'verified_position_interval' THEN e.evidence END AS e_evidence
FROM ({_INCOME_SQL}) i
LEFT JOIN LATERAL (SELECT r.* FROM trading.reviewed_income_attribution r
    WHERE (r.account_id,r.income_type,r.tran_id)=(i.account_id,i.income_type,i.tran_id)
    OFFSET 0) m ON m.event_time_utc >= $2 AND m.event_time_utc < $3
LEFT JOIN LATERAL (SELECT r.* FROM trading.derived_income_attribution r
    WHERE (r.account_id,r.income_type,r.tran_id)=(i.account_id,i.income_type,i.tran_id)
    OFFSET 0) e ON e.event_time_utc >= $2 AND e.event_time_utc < $3
ORDER BY i.event_time_utc,i.income_type,i.tran_id"""


async def stream_plan(conn, policy, end, data, quantities, links, proofs):
    """Use the caller's serializable transaction for the cursor and all savepoints."""
    if not conn.is_in_transaction() or await conn.fetchval('SHOW transaction_isolation') != 'serializable':
        raise ClassicAttributionBlocked('classic_snapshot_required')
    replay = _replay(policy, end, data, quantities, links)
    page = snapshot_planner(data['fills'],data['trades'],links,data['conditions'],replay,incremental=True)
    cursor = await conn.cursor(_STREAM,policy.account_id,policy.classic_flat_at,end)
    orders, pending, inserted = {}, [], 0
    # Bound transient fill-ID proofs even for long position histories.
    batch = max(1,min(256,65536//max(1,len(data['fills']))))
    while True:
        if pressure():
            raise ReplayPressure('income_page_pressure')
        rows = await cursor.fetch(batch)
        if not rows:
            break
        raw, manual, existing = [], [], []
        for row in rows:
            raw.append({k:v for k,v in row.items() if not k.startswith(('e_','m_'))})
            for prefix,target in (('m_',manual),('e_',existing)):
                if row[prefix+'strategy'] is not None:
                    item = {k[2:]:v for k,v in row.items() if k.startswith(prefix)}
                    item.update({k:row[k] for k in ('account_id','income_type','tran_id')})
                    target.append(item)
        part = page(raw,manual,existing)
        if part['conflicts']:
            raise ClassicAttributionBlocked('classic_income_owner_conflict')
        for o in part['order_rows']:
            orders[o['account_id'],o['symbol'],str(o['order_id'])]=o
        pending.extend(part['rejected'])
        if part['derived_rows']:
            for derived in part['derived_rows']:
                if derived['method']=='verified_position_interval':
                    derived['evidence']['classic_history_acceptance']={
                        'receipt_sha256':policy.receipt_sha256,
                        'flat_evidence_sha256':policy.classic_flat_evidence_sha256,
                        'position_at_cutoff':proofs[derived['symbol']]}
            if pressure():
                raise ReplayPressure('income_write_pressure')
            written = await apply_plan(conn,dict(part,order_rows=[]),coverage_complete=True)
            inserted += written['income_rows_seen']
        del part
    plan = _finish(dict(order_rows=list(orders.values()),derived_rows=[],rejected=pending,
                        conflicts=[]),replay,data)
    result = await apply_plan(conn,plan,coverage_complete=True)
    result['income_rows_seen'] = inserted
    return plan,result
