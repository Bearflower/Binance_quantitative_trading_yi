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
from scripts.audit_algo_attribution import _fetch_links, _CLASSIC_CONDITIONS, MAX_ALGO_WINDOW_MS
from scripts.reconcile_income_attribution import (
    verified_fact_cutoff, verified_position_at_cutoff, build_replay_by_symbol,
    snapshot_planner, plan_reconciliation, apply_plan, _INCOME_SQL, _TRADE_SQL, _MANUAL_SQL,
    _EXISTING_SQL, _CURSOR_SQL,
)


# Patch B：algo 链接「窗口粒度」模块级冻结缓存。
# 采样器是长驻进程，窗口闭合且全部行终态后不再变化，重复重抓纯属浪费签名配额。
# 键严格按 PLAN：(account, mode, endpoint, symbol, left, right, limit, cutover)。
# 值：{rows: 已处理的链接行列表, terminal: 全部行终态, observed_ms: 观测时刻}。
# 冻结条件（全部满足）：right <= min(fill 覆盖水位, 交易所 now) - 6d；
#   窗口内每行 actualOrderId>0 且 algoStatus 已终态。
# 开放窗口和已闭合窗口均需比对成交时间序列，补录导致序列变化时重抓。
_LINK_CACHE: dict = {}

# algo 单的终态集合（不再变化）。Binance allAlgoOrders 的 algoStatus 取值。
_TERMINAL_ALGO_STATUSES = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})


def _window_indexes_for_fills(fill_times_ms, start_ms):
    """依据每笔成交时间算出真正需要的 6 天窗口索引集合。

    ``fill_times_ms`` 为该币种区间内每笔成交的 trade_time_utc（毫秒）。
    返回 ``floor((trade_time - start)/6d)`` 去重后的集合；空集合 = 该币种
    无成交，不应发任何链接请求。
    """
    if not fill_times_ms:
        return set()
    return {int((t - start_ms) // MAX_ALGO_WINDOW_MS) for t in fill_times_ms
            if t >= start_ms}


def _window_closed(right_ms, fill_watermark_ms, exchange_now_ms):
    """窗口右侧已闭合：min(成交水位, 交易所 now) 至少领先窗口右缘一个完整 6 天窗。"""
    return min(fill_watermark_ms, exchange_now_ms) - MAX_ALGO_WINDOW_MS >= right_ms


def _rows_terminal(rows):
    """窗口内每行 algoStatus 均为终态（空窗口视为终态）。"""
    return all((r.get("algo_status") or "").upper() in _TERMINAL_ALGO_STATUSES for r in rows)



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


async def _read_link_batches(client, symbols, start_ms, end_ms, batch_windows, *,
                            account=None, cutover_ms=None, fill_times_by_symbol=None,
                            fill_watermark_ms=None, exchange_now_ms=None):
    """按实际需要的窗口集合抓取 algo 链接行，终态闭合窗口命中冻结缓存。

    Patch B 收敛：旧实现对每个币种发「全部 6 天窗口」（13 币种 × 6 ≈ 78 次签名
    GET/分钟）。现在按每币种实际成交时间算出需要的窗口集合（无成交窗口不请求），
    并对终态且闭合的窗口复用模块级冻结缓存。

    参数（全部由调用方传入，保持默认行为向后兼容）：
      ``account``/``cutover_ms``：缓存键必需；``fill_times_by_symbol``：每币种
      成交时间列表（毫秒），为 ``None`` 时回退全窗口旧行为（fail-safe）；
      ``fill_watermark_ms``/``exchange_now_ms``：冻结判定的两个水位。

    预检按**实际将发出的请求数**调用 ``check_link_batch``，不得沿用旧的
    ``batch_windows`` 估算值多扣。缓存命中的窗口不发请求、不计预检。
    """
    # fill_times_by_symbol 缺失或异常 → fail-safe 回退旧全窗口语义（不 fail-open 到少请求）。
    # 这里必须完全复刻旧实现：batch_windows 为 0 时一次抓全部 symbols；否则每 symbol
    # 一次 check_link_batch + _fetch_links([symbol])，保持调用次数与预检语义一致。
    # A successful full preflight is not a reason to discard verified fill
    # windows. Keep unscoped/manual callers out of the shared account cache.
    if fill_times_by_symbol is None or not account or cutover_ms is None:
        if not batch_windows:
            return await _fetch_links(client, symbols, start_ms, end_ms)
        from shared.egress_budget import check_link_batch
        links = []
        for symbol in symbols:
            await check_link_batch(batch_windows)
            links.extend(await _fetch_links(client, [symbol], start_ms, end_ms))
        return links
    from shared.egress_budget import check_link_batch
    pm = getattr(client, "use_unified_account", True) is not False
    endpoint = "/papi/v1/um/algo/allAlgoOrders" if pm else "/fapi/v1/allAlgoOrders"
    mode = "pm" if pm else "classic"
    eff_cutover = cutover_ms if cutover_ms is not None else 0
    if fill_watermark_ms is None:
        fill_watermark_ms = end_ms
    if exchange_now_ms is None:
        exchange_now_ms = end_ms

    links = []
    for symbol in symbols:
        # 该币种真正需要的窗口索引集合；无成交 → 空集合 → 不发任何请求。
        needed = _window_indexes_for_fills(fill_times_by_symbol.get(symbol, []), start_ms)
        if not needed:
            continue
        # 按窗口索引建桶：缓存命中与实抓结果都放进对应桶，最后按 sorted(buckets) 拼接，
        # 保证 links 的窗口顺序与旧实现逐窗口升序一致（避免中间窗口命中、两侧实抓时
        # 出现 w0,w2,w1 的乱序）。窗口内行序由各自抓取路径保留，桶拼接顺序确定。
        buckets = {}
        to_fetch = set()
        fill_times = sorted(fill_times_by_symbol.get(symbol, []))
        fill_marks = {}
        for index in sorted(needed):
            left_i = start_ms + index * MAX_ALGO_WINDOW_MS
            right_i = min(left_i + MAX_ALGO_WINDOW_MS, end_ms)
            mark = tuple(t for t in fill_times if left_i <= t < right_i)
            fill_marks[index] = mark
            closed = _window_closed(right_i, fill_watermark_ms, exchange_now_ms)
            cache_key = (account, mode, endpoint, symbol, left_i, right_i, 1000, eff_cutover)
            cached = _LINK_CACHE.get(cache_key)
            if (closed and cached and cached["terminal"]
                    and cached.get("fill_mark") == mark):
                buckets[index] = list(cached["rows"])
                continue
            if not closed:
                # 开放窗口只要成交集合未变化且行均终态，也可复用已有结果；
                # 任何新成交/回补成交都会改变 mark，从而强制重抓。
                open_key = (account, mode, endpoint, symbol, left_i, 'open', eff_cutover)
                open_cached = _LINK_CACHE.get(open_key)
                if (open_cached and open_cached.get("terminal")
                        and open_cached.get("fill_mark") == mark):
                    buckets[index] = list(open_cached["rows"])
                    continue
            to_fetch.add(index)
        if to_fetch and batch_windows:
            await check_link_batch(len(to_fetch))
        # on_window 回调：把本轮实抓到的窗口行按索引落桶，并写入冻结缓存（仅闭合且终态时）。
        def _cache_window(sym, idx, w_left, w_right, window_rows,
                          _account=account, _eff_cutover=eff_cutover,
                          _watermark=fill_watermark_ms, _now_ms=exchange_now_ms):
            buckets[idx] = list(window_rows)
            key = (_account, mode, endpoint, sym, w_left, w_right, 1000, _eff_cutover)
            closed = _window_closed(w_right, _watermark, _now_ms)
            terminal = _rows_terminal(window_rows)
            if terminal:
                if closed:
                    _LINK_CACHE[key] = {
                        "rows": list(window_rows),
                        "terminal": True,
                        "observed_ms": _now_ms,
                        "fill_mark": fill_marks[idx],
                    }
                else:
                    open_key = (_account, mode, endpoint, sym, w_left, 'open', _eff_cutover)
                    _LINK_CACHE[open_key] = {
                        "rows": list(window_rows),
                        "terminal": True,
                        "observed_ms": _now_ms,
                        "fill_mark": fill_marks.get(idx),
                    }
        await _fetch_links(
            client, [symbol], start_ms, end_ms,
            window_indexes=to_fetch, on_window=_cache_window)
        for index in sorted(buckets):
            links.extend(buckets[index])
    return links


async def reconcile_classic_attribution(db, client, acceptance=None, *, read_deadline=None,
                                        phases=None):
    """Verify external positions, then re-read/replay/write in SERIALIZABLE.

    ``acceptance`` may pin a caller's revision; it is never trusted instead of
    rereading the administrator receipt. Any API failure aborts without writes.

    ``phases``：可选诊断容器（dict）。若传入，则在各阶段开始/完成时记录
    ``phases['phase']``（当前阶段名）与 ``phases['elapsed_ms']``（自调用起累计耗时）。
    异常路径下 phases 保留「最近进行中」的阶段，供调用方记日志定位；不改变返回值、
    不进入 financial payload、不携带敏感信息。默认 None 时无任何开销。
    """
    def _mark(name):
        if phases is not None:
            phases['phase'] = name
            phases['elapsed_ms'] = round((time.monotonic() - call_start) * 1000)

    call_start = time.monotonic()
    _mark('uid')
    if (not isinstance(client,ReadOnlyBinanceClient) or client.use_unified_account
            or client.testnet or client.base_url.rstrip('/')!='https://fapi.binance.com'):
        raise ClassicAttributionBlocked('classic_readonly_production_client_required')
    account=os.environ.get('TRADE_ACCOUNT_ID','default')
    uid = await _bounded_read(read_deadline, 'uid', signed_spot_uid_sha256, client,
                              require_classic_read=True)
    policy=await read_history_acceptance(db,account,expected_uid=uid)
    if policy is None:
        return dict(status='NOT_ENABLED',ready=False,pending=['classic_history_acceptance_missing'],reason='classic_history_acceptance_missing')
    if acceptance is not None and acceptance.receipt_sha256!=policy.receipt_sha256:
        raise ClassicAttributionBlocked('classic_acceptance_changed')
    start=policy.classic_flat_at
    target_ms=int(time.time()*1000)-1000
    target=datetime.fromtimestamp(target_ms/1000,timezone.utc)
    _mark('preliminary_facts')
    async with db.pool.acquire() as connection:
        # Wait for any in-flight income writer before taking the snapshot.
        async with income_account_lock(connection,account):
            async with connection.transaction(isolation='repeatable_read',readonly=True):
                await require_income_integrity(connection,account)
                preliminary=await _facts(connection,account,start,target,
                    **({'preliminary':True} if os.getenv('AI_RISK_OWNER')=='worker' else {}))
                # Patch B 裁定：在第一个只读事务里增加一条轻量查询，返回区间内
                # 每笔成交的 (symbol, trade_time_utc) 两列（不取整行）。用这批时间戳
                # 算出每个币种真正需要的 6 天窗口集合，避免对无成交窗口发签名 GET。
                # 当前生产该表 32 天仅 2348 行、135 笔成交，开销可忽略。
                # 失败或返回异常 → fill_times_by_symbol=None，_read_link_batches
                # fail-safe 回退旧全窗口行为（不 fail-open 到少请求）。
                fill_times_by_symbol = None
                try:
                    left_ms = int(start.timestamp()*1000)
                    fill_rows = await connection.fetch(
                        'SELECT symbol, trade_time_utc FROM trading.execution_fact_fill '
                        'WHERE account_id=$1 AND trade_time_utc >= to_timestamp($2/1000.0) '
                        'AND trade_time_utc < to_timestamp($3/1000.0)',
                        account, left_ms, target_ms)
                    fill_times_by_symbol = {}
                    for fr in fill_rows:
                        sym = fr['symbol']
                        if sym:
                            fill_times_by_symbol.setdefault(sym, []).append(fr['trade_time_utc'])
                except Exception:
                    fill_times_by_symbol = None
    _mark('watermark')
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
    # 把成交时间（datetime）转成毫秒，并按 end_ms 截断：只保留归因截止前的成交。
    fill_times_ms_by_symbol = None
    if fill_times_by_symbol is not None:
        fill_times_ms_by_symbol = {
            sym: [int(t.timestamp()*1000) for t in ts if t is not None and int(t.timestamp()*1000) < end_ms]
            for sym, ts in fill_times_by_symbol.items()}
    _mark('window_budget')
    from shared.egress_budget import attribution_active, plan_attribution_window
    batch_windows = 0
    if symbols and attribution_active():
        from scripts.audit_algo_attribution import MAX_ALGO_WINDOW_MS
        span_ms = end_ms - int(start.timestamp()*1000)
        windows = (span_ms + MAX_ALGO_WINDOW_MS - 1) // MAX_ALGO_WINDOW_MS
        batch_windows = await _bounded_read(read_deadline, 'window_budget', plan_attribution_window, len(symbols), windows)
    quantities={}; proofs={}
    _mark('positions')
    for index, symbol in enumerate(symbols):
        # 记录当前币种序号：超时/异常时 phases 保留「正在处理第几个币种」。
        if phases is not None:
            phases['symbol'] = symbol
            phases['symbol_index'] = index
        quantity, reason, proof = await _bounded_read(
            read_deadline, 'positions', verified_position_at_cutoff, client, symbol, end_ms)
        if reason:
            return dict(status='BLOCKED_DATA',ready=False,pending=[reason],reason=reason,symbol=symbol,end_ms=end_ms,coverage_end_ms=end_ms)
        quantities[symbol]=quantity;proofs[symbol]=proof
    # 交易所水位：用 target_ms（= now-1s）作为 exchange_now_ms；fill 覆盖水位用 end_ms。
    cutover_ms = account_cutover_ms(account)
    _mark('links')
    links = await _bounded_read(read_deadline, 'links', _read_link_batches, client, symbols,
                                int(start.timestamp()*1000), end_ms, batch_windows,
                                account=account, cutover_ms=cutover_ms,
                                fill_times_by_symbol=fill_times_ms_by_symbol,
                                fill_watermark_ms=end_ms, exchange_now_ms=target_ms) if symbols else []
    _mark('before_replay')
    if read_deadline is not None and time.monotonic() >= read_deadline:
        raise AttributionReadTimeout('before_replay')
    links=[dict(row,account_id=account) for row in links]
    _mark('replay')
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
                # Patch B-4：_TRADE_SQL 从「按币种全量」收敛为「按窗口内 fills 的
                # order_id 集合」。同一 order_id 全部行都返回（无 DISTINCT/LIMIT），
                # 不按 executed_at 裁剪（跨窗口成交保留），order_id 为空的 fills 不计入。
                fill_order_ids = sorted({str(f["order_id"]) for f in data["fills"]
                                         if f.get("order_id") is not None})
                data['trades']=await materialize(connection,_TRADE_SQL,account,fill_order_ids)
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
    _mark('done')
    return dict(status='PARTIAL' if plan['rejected'] else 'VERIFIED',account_id=account,
        uid_sha256=uid,ready=not plan['rejected'],pending=plan['rejected'],coverage_end_ms=end_ms,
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
