"""Prospective HRS equity collection; missing source facts never authorize entries.

The service owns no exchange credentials or API lifetime. ``refresh`` first uses
ExecutionFactExporter/PostgresExecutionFactsSink/collect_window, with a fresh
exporter so completed old windows cannot hide late events. It then holds exactly
one lease: income session guard -> account policy session lock -> repeatable-read
transaction -> loss lock -> checkpoint/evidence/projection writes. API requests and the
optional recorder happen outside that transaction. The caller owns task creation.

A segment starts once from current DB allocation plus exact current-period HRS
net income. Existing positions require complete fresh fill coverage, exact owners,
active claims and two agreeing account inventories; cached partial sums never
prove ownership. A filled reservation needs authenticated terminal/full-fill proof.
Opening marked equity establishes NAV 1 and makes no pre-activation return claim.
No startup,
deposit or allocation change reseeds a segment. An administrator must install the
allocation mutation journal before a new segment begins. Every later committed
allocation delta is replayed; uncertain commit-time NAV fails closed.
Daily/rolling boundaries use reconstructed inventory plus actual closed historical
mark-price bars when needed, retaining true mark and availability timestamps.
Funding owners are independently reconstructed backwards from verified current
inventory and complete fills; derived labels alone are never human review. Known
held funding deadlines independently observed before settlement require an exact
authoritative receipt or a published zero rate with an actual settlement mark.
Forecasts survive denial/restart; a ready projection expires at the next deadline.
Late pre-activation credits append an audited anchor revision and rebuild saved
valuations, preserving all rolling latches and same-day daily latches.

Environment: TRADE_ACCOUNT_ID; HRS_EQUITY_ALLOW_INCEPTION=true explicitly permits
labelled inception protection; HRS_EQUITY_REFRESH_SECONDS defaults to 30. The
projection always expires by source as_of+120s, regardless of collection duration.
"""
import asyncio
import copy
from dataclasses import asdict, replace
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from shared.hrs_equity_storage import equity_payload_sql, storage_mode, write_equity
from pathlib import Path
import uuid
from time import monotonic

import structlog

from scripts.collect_execution_facts import collect_window
from scripts.export_execution_facts import ExecutionFactExporter
from shared.accounting.account_cutover import (
    account_cutover_ms, order_epoch,
    coverage_watermark, INCOME_SOURCES, FILL_SOURCES,
)
from shared.accounting.economic_ledger import INCOME_TYPES, income_windows
from shared.accounting.income_integrity import income_account_lock, require_income_integrity
from shared.accounting.history_tolerance import HistoryAcceptanceError, read_history_acceptance
from shared.accounting.equity_bridge import signed_spot_uid_sha256
from shared.accounting.report_reader import read_monthly_economic_report,_OWNER_SQL
from shared.execution_facts_sink import PostgresExecutionFactsSink

from .equity_evidence import (
    EvidenceBlocked, allocation_evidence, allocation_event_changes, attributed_incomes, canonical,
    certify_opening_inventory,attribute_funding_from_inventory,historical_boundary_observation,require_funding_publication,certify_reduce_only_lifecycle,FUNDING_SOURCE_CONTRACT,certify_owned_inventory_paths,
    flat_boundary_observation, number, order_key, order_owners, owned_fill_positions, prove_positions, OwnedFillReplay,
)
from .equity_history_gap import BAR_SOURCE, reconstruct_gaps, replay_inception_latches, gap_nav_envelopes, apply_conservative_bounds, verify_mark_receipts, revalue_gap_bounds, plan_event_gaps, EVENT_GAP_KIND, mark_scope, gap_receipt_active
from .accepted_live_gap import KIND as ACCEPTED_LIVE_GAP_KIND, MAX_BARS as ACCEPTED_LIVE_MAX_BARS, plan_live_gap, reconstruct_live_gap, live_gap_envelopes
from .equity_reconciliation import RebuiltHistory, ReconciliationSource,rebuild_history,activate_reconciliation,effective_checkpoints
from .funding_reference import read_forecasts_prefix,load_forecasts_ref,evidence_forecasts_ref,verify_stored_prefixes
from .loss_gate import GateHistory, SHANGHAI, evaluate_loss_gate
from .loss_gate_repository import LossGateSession, RepositoryConflict, ledger_from_dict, ledger_to_dict

# execution_fact_cursor 游标查询 SQL：用于覆盖证明（_prove_history_coverage）、
# 建仓路径前缀（_opening_fill_prefixes）、new_coin 生命周期（_new_coin_lifecycle）三处，
# 保持 SQL 完全一致，避免不同调用各自手写漂移。
_CURSOR_COVERAGE_SQL = '''SELECT source, account_id, income_type, symbol, window_start_ms,
    covered_until_ms, page_complete, request_status FROM trading.execution_fact_cursor
    WHERE account_id=$1 AND covered_until_ms >= $2'''
from .risk_ledger import CashFlow, LedgerNotReady, LedgerObservation, PositionMark, initialize_ledger, reconcile_ledger
from .history_tolerance import accepted_history, verify_resume_sampling_amendment, observed_historical_incomes, retained_income_events, observed_gate, AcceptedAllocationSelector

log = structlog.get_logger()


class _FreshSink:
    """强制新鲜重读；事实写入保留，游标推进由 write_cursors 决定。

    经典账户（cutover 非 None，独立采集器已有游标写者）→ write_cursors=False → save_cursor no-op。
    PM 账户（use_unified_account=True 或 cutover is None，无独立游标写者）→ write_cursors=True → 委托写游标。
    load_cursor 恒返回 None 以保持每轮重读语义。
    事实 upsert_fills/upsert_income 仍正常落库（供 _read_source 与 coverage_watermark 读取）。
    """
    def __init__(self, db, *, write_cursors: bool = False):
        self.sink = PostgresExecutionFactsSink(db)
        self.write_cursors = write_cursors

    async def load_cursor(self, *args):
        return None

    async def save_cursor(self, cursor):
        if not getattr(self, 'write_cursors', False):
            # no-op：游标交给独立采集器推进
            return None
        return await self.sink.save_cursor(cursor)

    def __getattr__(self, name):
        return getattr(self.sink, name)


class _SnapshotDB:
    def __init__(self, connection, owners=()):
        self.connection = connection
        self.owners=owners

    async def fetch_all(self, query, *args):
        rows=list(await self.connection.fetch(query,*args))
        if query==_OWNER_SQL:
            rows.extend(row for row in self.owners if row['account_id']==args[0] and str(row['order_id']) in args[1] and row['symbol'] in args[2])
        return rows


def _runtime_forecasts(forecasts):
    """Only an evaluated view is normalized; retained source payloads stay exact."""
    unique={canonical(row)[1]:row for row in forecasts}
    return [dict(row,**{key:datetime.fromisoformat(row[key]) if isinstance(row[key],str) else row[key]
                       for key in ('source_time','received_at','next_funding_time')}) for row in unique.values()]


def _drawdown_budget_evidence(state, gate_state, samples, evidence):
    """复用本事务的有效历史，固化新增风险预算；不读取另一份峰值。"""
    from .drawdown_budget import build_drawdown_budget
    if gate_state.day != state.as_of.astimezone(SHANGHAI).date():
        raise ValueError('drawdown daily origin day mismatch')
    start = max(state.inception, state.as_of-timedelta(days=30))
    peaks = [state.nav]
    for point in samples:
        if (point.segment_id != state.segment_id or point.as_of > state.as_of
                or point.units <= 0 or point.equity / point.units != point.nav):
            raise ValueError('drawdown effective checkpoint mismatch')
        if point.as_of >= start:
            peaks.append(point.nav)
    for bound in evidence.get('history_gap_bounds', {}).get('bounds', ()):
        when = datetime.fromisoformat(bound['as_of'])
        peak = Decimal(str(bound['high_nav']))
        if not peak.is_finite() or peak <= 0 or when > state.as_of:
            raise ValueError('drawdown conservative peak invalid')
        if when >= start:
            peaks.append(peak)
    return build_drawdown_budget(
        account_id=evidence['account_id'], ledger_version=evidence['result']['ledger_version'],
        equity=state.equity, units=state.units, rolling_peak_nav=max(peaks),
        day_origin_nav=gate_state.day_origin_nav, existing_incremental_risk=Decimal(0),
        as_of=state.as_of, segment_id=state.segment_id,
        daily_segment_id=state.segment_id, rolling_segment_id=state.segment_id,
    ).to_dict()


class HrsEquityService:
    def __init__(self, db, api, capital_mgr, position_manager, recorder=None):
        self.db, self.api, self.capital_mgr = db, api, capital_mgr
        self.position_manager, self.recorder = position_manager, recorder
        self.account = os.getenv('TRADE_ACCOUNT_ID', 'default')
        self.clock = lambda: datetime.now(timezone.utc)
        self.allow_inception = os.getenv('HRS_EQUITY_ALLOW_INCEPTION', '').lower() == 'true'
        self.refresh_seconds = float(os.getenv('HRS_EQUITY_REFRESH_SECONDS', '30'))
        if not 0 < self.refresh_seconds <= 120:
            raise ValueError('equity_refresh_interval_invalid')
        # 近期新鲜重读窗口（分钟）：窗口内 API 全量重读，窗口前依赖连续采集器游标水位证明。
        # 禁止硬编码；默认 1440（24h）由 docker-compose.yml 提供。
        # 取值范围 [1, 10080]（最多 7 天）；非法值回退默认 1440 并打 warning。
        try:
            fresh_minutes = int(os.getenv('HRS_EQUITY_FRESH_WINDOW_MINUTES', '1440'))
        except (ValueError, TypeError):
            log.warning('equity_fresh_window_non_numeric_degraded',
                        raw=os.getenv('HRS_EQUITY_FRESH_WINDOW_MINUTES'))
            fresh_minutes = 1440
        if not 1 <= fresh_minutes <= 10080:
            log.warning('equity_fresh_window_out_of_range_degraded', value=fresh_minutes, fallback=1440)
            fresh_minutes = 1440
        self.fresh_window_ms = fresh_minutes * 60 * 1000
        self._closed = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self._last_refresh_completed = None
        self._anchor_inventory=()
        self._order_source_cache={}
        self._mark_bar_cache={}
        self._history_uid_cache = None

    async def _history_acceptance(self):
        if getattr(self.api, 'use_unified_account', True) is not False:
            return None
        policy = await read_history_acceptance(self.db, self.account, now=self._now())
        if policy is None:
            return None
        # A cached UID belongs to this exact credential and immutable receipt.
        fingerprint = hashlib.sha256(self.api._api_key.encode()).hexdigest()
        key = (fingerprint, policy.receipt_sha256)
        if self._history_uid_cache is None or self._history_uid_cache[0] != key:
            uid = await signed_spot_uid_sha256(self.api, require_classic_trading=True)
            self._history_uid_cache = (key, uid)
        return await read_history_acceptance(self.db, self.account, now=self._now(),
                                             expected_uid=self._history_uid_cache[1])

    def _now(self):
        value = self.clock()
        if value.tzinfo is None:
            raise EvidenceBlocked('collector_clock_naive')
        return value.astimezone(timezone.utc)

    async def close(self):
        self._closed.set()

    async def run(self):
        while not self._closed.is_set():
            if self._last_refresh_completed is not None:
                delay = self.refresh_seconds - (monotonic() - self._last_refresh_completed)
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._closed.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    # A foreground refresh may have completed during this wait.
                    # Recompute its cooldown before beginning another full scan.
                    continue
            await self.refresh(background=True)

    async def _capture(self):
        started = self._now()
        inventory = await self.api.get_position()
        independent = await self.api.get_um_account_positions()
        open_orders = await self.api.get_open_orders()
        if not isinstance(open_orders, list):
            raise EvidenceBlocked('open_order_inventory_missing')
        local = self.position_manager.get_all_positions()
        if not isinstance(local, dict):
            raise EvidenceBlocked('local_position_inventory_missing')
        marks = {}
        for symbol in sorted(local):
            marks[symbol] = await self.api._request('GET', '/fapi/v1/premiumIndex',
                                                   params={'symbol': symbol}, signed=False)
        settled={}
        pending=await self.db.fetch_all("SELECT * FROM trading.entry_risk_reservation WHERE account_id=$1 AND strategy_id='hrs' AND state<>'released'",self.account)
        for row in pending:
            if row.get('quantity') is None:
                continue
            order=await self.api.get_order_by_client_id(row['symbol'],row['client_order_id'])
            if (isinstance(order,dict) and order.get('symbol')==row['symbol']
                    and order.get('clientOrderId')==row['client_order_id'] and order.get('status')=='FILLED'
                    and number(order.get('executedQty'),'settled_entry_quantity')==number(row['quantity'],'reservation_quantity')
                    and number(order.get('origQty'),'settled_entry_original_quantity')==number(row['quantity'],'reservation_quantity')):
                settled[row['client_order_id']]={key:order.get(key) for key in ('symbol','orderId','clientOrderId','status','executedQty','origQty','side','time')}
        captured = self._now()
        if not timedelta(0) <= captured-started <= timedelta(seconds=120):
            raise EvidenceBlocked('inventory_capture_stale')
        return copy.deepcopy(dict(started_at=started, captured_at=captured, inventory=inventory,
                    independent=independent, open_orders=open_orders, local=local, marks=marks,settled_reservations=settled))

    async def _prove_history_coverage(self, proof_start, collection_start, snapshot):
        """纯只读覆盖证明：验证 [proof_start, collection_start) 区间已被连续采集器覆盖。

        对 4 类 income（kind, symbol=None）与需要覆盖的 symbol 的 fills，
        用 coverage_watermark 读取 execution_fact_cursor 游标水位。
        水位 < collection_start → 返回 gaps 列表（空列表表示全部覆盖）。

        证明的 symbol 集合包含：
          - 当前持仓 symbol（positionAmt!=0）
          - trading.execution_fact_fill 在 [proof_start, collection_start) 内出现过的 symbol
          - trading.execution_fact_income 在同区间出现过的 symbol（如 funding/commission 等）
        这样既避免关仓币种静默缺失，也避免 backfill 每轮重读历史。

        DB 错误必须 fail-closed：任何 cursor / fact_fill / fact_income 查询异常
        都直接抛出，不做 try/except 静默降级。

        该方法不发任何 API，纯 DB 读。
        """
        if proof_start >= collection_start:
            return []

        # 与 continuous_execution_facts.py 口径一致：读取从证明下界开始的游标。
        # 下界用 proof_start（实际证明起点），不用 cutover 避免 PM 过渡态把
        # covered_until < cutover 的 PM 游标筛掉。
        cutover = account_cutover_ms(self.account)
        cursors = await self.db.fetch_all(
            _CURSOR_COVERAGE_SQL, self.account, proof_start,
        )

        gaps: list[str] = []
        # income 覆盖：用 income_windows 与报告/采集器同口径（SPECIAL_FUNDING_FEE 的 left
        # 会被夹到 2026-09-10），不再对 4 类一律用 proof_start。
        for kind, left in income_windows(proof_start, collection_start):
            watermark = coverage_watermark(
                cursors, self.account, left, collection_start,
                INCOME_SOURCES, kind, None,
            )
            if watermark < collection_start:
                gaps.append(f'income:{kind}:{proof_start}-{collection_start}')

        # 收集需要 fills 覆盖的 symbol：
        symbols: set[str] = set()
        # a) 当前持仓 symbol（positionAmt!=0）—— number 解析失败必须 fail-closed
        for row in snapshot.get('inventory', []):
            if isinstance(row, dict) and row.get('symbol'):
                amt = number(row.get('positionAmt'), 'position_quantity_missing')
                if amt != 0:
                    symbols.add(row['symbol'])

        # b) execution_fact_fill 在 [proof_start, collection_start) 内出现过的 symbol
        #    （income symbol 由 kind 流覆盖，不需单独的 fills 覆盖）—— DB 错误直接抛
        left_dt = datetime.fromtimestamp(proof_start / 1000, timezone.utc)
        right_dt = datetime.fromtimestamp(collection_start / 1000, timezone.utc)
        fill_rows = await self.db.fetch_all(
            'SELECT DISTINCT symbol FROM trading.execution_fact_fill '
            'WHERE account_id=$1 AND trade_time_utc >= $2 AND trade_time_utc < $3 '
            'AND symbol IS NOT NULL AND symbol<>$4',
            self.account, left_dt, right_dt, '',
        )
        symbols.update(row['symbol'] for row in fill_rows
                       if row.get('symbol') and row['symbol'] not in ('', 'UNKNOWN'))

        for symbol in sorted(symbols):
            watermark = coverage_watermark(
                cursors, self.account, proof_start, collection_start,
                FILL_SOURCES, None, symbol,
            )
            if watermark < collection_start:
                gaps.append(f'fills:{symbol}:{proof_start}-{collection_start}')

        return gaps

    async def _collect(self, start_ms, collection_start, end_ms, snapshot):
        """账本起点 start_ms 与 API 采集起点 collection_start 解耦。

        - 经典账户显式计算 proof_start = max(start_ms, cutover)；PM 账户 proof_start=start_ms。
          覆盖证明用 proof_start 下界，避免对切点之前区间做无意义水位证明。
        - collection_start 也夹取到 >= proof_start，保证 API 采集不会早于覆盖证明下界。
        - 先用 _prove_history_coverage 纯只读证明 [proof_start, collection_start) 已被
          连续采集器覆盖；不足 → 抛 EvidenceBlocked('source_collection_incomplete')。
        - 再对 [collection_start, query_end) 调用 collect_window 做新鲜采集（受历史
          读取预算控制）。
        - 末尾持仓 symbol 的 export_fills 循环也从 collection_start 开始（只对新鲜区间
          发 API；更早区间若未被覆盖已由上述证明拦截）。
        """
        cutover = account_cutover_ms(self.account)
        use_unified = getattr(self.api, 'use_unified_account', True)
        if not use_unified and cutover is not None:
            # 经典账户：覆盖证明下界夹取到切点之后
            proof_start = max(start_ms, cutover)
        else:
            proof_start = start_ms
        # collection_start 不能早于 proof_start，否则覆盖空区间矛盾
        collection_start = max(collection_start, proof_start)

        # 1) 覆盖证明：证明不了直接 fail-closed，不等 collect_window 发 API
        gaps = await self._prove_history_coverage(proof_start, collection_start, snapshot)
        if gaps:
            raise EvidenceBlocked('source_collection_incomplete')

        # 经典账户（独立连续采集器写游标）→ no-op；PM（无独立游标写者）→ 委托写游标
        _sink_write_cursors = use_unified or cutover is None
        exporter = ExecutionFactExporter(self.account, self.api, _FreshSink(self.db, write_cursors=_sink_write_cursors))
        # Wire income times are inclusive milliseconds; report_reader uses a
        # half-open range. Collect/query [start, as_of_ms+1) to include all
        # authoritative events exactly at the valuation millisecond.
        query_end = end_ms + 1
        if not use_unified:
            if cutover is None or cutover > end_ms:
                raise EvidenceBlocked('classic_collection_outside_epoch')
        elif cutover is not None:
            if end_ms >= cutover:
                raise EvidenceBlocked('pm_collection_outside_epoch')
            query_end = min(query_end, cutover - 1)

        # 2) 新鲜采集：只对 [collection_start, query_end) 发 API。
        # 经典账户时 collect_start 被显式夹到 cutover 之后，使 collect_window 内部
        # 的 classic backfill 段（cutover < start_ms 时的 fills 补齐）条件直接为假，
        # 不依赖其内部 pending 集合逻辑自然跳过。income 缺口已由覆盖证明拦截，
        # 不依赖 backfill 补 income。
        collect_start = collection_start
        if not use_unified and cutover is not None:
            collect_start = max(collect_start, cutover)
        if collect_start < query_end:
            result = await collect_window(
                exporter, self.db, collect_start, query_end, pause_seconds=0,
            )
        else:
            # 切点之后没有新鲜窗口：跳过 API 采集，构造空结果
            result = {
                "account_id": self.account,
                "start_ms": collect_start, "end_ms": query_end - 1,
                "income_events_observed": 0, "fill_events_observed": 0,
                "backfill_windows": 0, "symbol_count": 0,
                "live_window_complete": True, "complete": True, "gaps": [],
            }

        # 3) 末尾持仓 symbol 显式重读：也只对 [collection_start, query_end) 发 API
        # （更早区间若未被覆盖已由覆盖证明拦截）。
        symbols = {row['symbol'] for row in snapshot.get('inventory', [])
                   if isinstance(row, dict) and row.get('symbol')
                   and number(row.get('positionAmt'), 'position_quantity_missing') != 0}
        for symbol in sorted(symbols):
            # collect_window applies the seven-day API limit. Reuse it for long
            # ranges; explicit symbol-only rereads are bounded the same way here.
            left = collection_start
            if not use_unified and cutover is not None:
                left = max(left, cutover)
            while left < query_end:
                right = min(left + 7*24*3600*1000, query_end)
                page = await exporter.export_fills(symbol, left, right)
                if page.errors or not page.page_complete:
                    result['gaps'].append(f'fills:{symbol}:{left}-{right}')
                left = right

        if result['gaps']:
            raise EvidenceBlocked('source_collection_incomplete')
        result['position_symbols_covered'] = sorted(symbols)
        # 声明 [collection_start, end_ms] 由 API 完整覆盖（供 _read_source 报告覆盖门使用）。
        # 仅经典账户生效：PM 账户 write_cursors=True 会自己推进游标，保持严格游标校验。
        # 已知假设（后续在知识库沉淀）：尾段 API 覆盖声明对「仅出现在 execution_fact_fill、
        # 且不在 trade_records/income 的已平仓 symbol」依赖连续采集器已落库事实，
        # 若采集器因异常漏落会导致 coverage_gaps 误判。
        snapshot['collection_start_ms'] = collection_start if (not use_unified and cutover is not None) else None
        return result

    async def _funding_publication_evidence(self,snapshot,start_ms,end_ms):
        """GET-only published rates plus durable, independently observed deadlines.

        A completed income page is deliberately absent from the finality proof.
        Forecasts are archived before ledger evaluation so denial/restart cannot
        erase a deadline. Source availability is retained, never backdated.
        """
        symbols=set(snapshot['local'])
        symbols.update(row['symbol'] for row in snapshot.get('authenticated_order_owners',()) if row['strategy']=='hrs')
        if snapshot.get('current_path_from'):
            rows=await self.db.fetch_all("SELECT DISTINCT symbol FROM trading.trade_records WHERE account_id=$1 AND strategy='hrs' AND symbol IS NOT NULL AND executed_at >= $2",self.account,snapshot['current_path_from'].astimezone(SHANGHAI).replace(tzinfo=None))
        else:
            rows=await self.db.fetch_all("SELECT DISTINCT symbol FROM trading.trade_records WHERE account_id=$1 AND strategy='hrs' AND symbol IS NOT NULL",self.account)
        symbols.update(row['symbol'] for row in rows)
        forecasts=[]
        for symbol,mark in snapshot['marks'].items():
            if isinstance(mark,dict) and mark.get('nextFundingTime') is not None and mark.get('time') is not None:
                forecasts.append(dict(symbol=symbol,source_time=datetime.fromtimestamp(int(mark['time'])/1000,timezone.utc),
                    received_at=snapshot['captured_at'],next_funding_time=datetime.fromtimestamp(int(mark['nextFundingTime'])/1000,timezone.utc),source='authenticated_premium_index'))
        if symbols:
            rows=await self.db.fetch_all("SELECT DISTINCT ON(symbol,next_funding_time) symbol,source_time,received_at,next_funding_time,payload_hash,raw_payload FROM public.ai_tuner_funding_schedule_observations WHERE symbol=ANY($1::text[]) AND next_funding_time >= $2 AND received_at <= $3 ORDER BY symbol,next_funding_time,source_time,received_at",sorted(symbols),datetime.fromtimestamp(start_ms/1000,timezone.utc),snapshot['captured_at'])
            forecasts.extend(dict(row,source='independent_funding_schedule') for row in rows)
        if forecasts:
            # Archive each source observation once; a fresh premium response
            # must not duplicate the whole month of timetable rows every cycle.
            batch=[]
            for forecast in forecasts:
                payload,digest=canonical(dict(forecasts=[forecast]))
                batch.append(dict(evidence_sha256=digest,payload=json.loads(payload)))
            await self.db.execute("INSERT INTO trading.hrs_funding_observation(account_id,evidence_sha256,available_at,payload) SELECT $1,x.evidence_sha256,$2,x.payload FROM jsonb_to_recordset($3::jsonb) AS x(evidence_sha256 text,payload jsonb) ON CONFLICT DO NOTHING",self.account,self._now(),json.dumps(batch))
        # A durable exact prefix is the sole runtime/reference source. COUNT
        # and rows share one snapshot, including real receipt availability.
        async with self.db.pool.acquire() as connection:
            async with connection.transaction(readonly=True,isolation='repeatable_read'):
                forecasts_ref,archived=await read_forecasts_prefix(connection,self.account,self._now())
        forecasts=_runtime_forecasts(archived)
        info=None
        if symbols:
            response=await self.api._request('GET','/fapi/v1/fundingInfo',params={},signed=False)
            info_at=self._now()
            metadata=await self.api._request('GET','/fapi/v1/exchangeInfo',params={},signed=False)
            if not isinstance(response,list) or not isinstance(metadata,dict) or not isinstance(metadata.get('symbols'),list):
                raise EvidenceBlocked('funding_contract_source_missing')
            selected={}
            for row in metadata['symbols']:
                if isinstance(row,dict) and row.get('symbol') in symbols:
                    if row['symbol'] in selected:
                        raise EvidenceBlocked('funding_contract_metadata_duplicate')
                    selected[row['symbol']]=row
            info=dict(response=response,available_at=info_at,metadata_available_at=self._now(),contract_symbols=selected,
                metadata_response_sha256=canonical(metadata)[1],source_contract=FUNDING_SOURCE_CONTRACT)
        published={}
        published_coverage={}
        for symbol in sorted(symbols):
            left=start_ms
            rates={}
            windows=[]
            while left<=end_ms:
                right=min(left+7*24*3600*1000-1,end_ms)
                result=await self.api.get_funding_rate_history(symbol,start_time=left,end_time=right,limit=1000)
                received=self._now()
                if not isinstance(result,list):
                    raise EvidenceBlocked('published_funding_rate_source_missing')
                for row in result:
                    if not isinstance(row,dict) or row.get('symbol',symbol)!=symbol or row.get('fundingTime') is None:
                        raise EvidenceBlocked('published_funding_rate_invalid')
                    at=int(row['fundingTime'])
                    # APIs/mocks may return a superset; only this real interval
                    # participates. Equal identities must still be identical.
                    if not left<=at<=right:
                        continue
                    if at in rates and rates[at]!=row:
                        raise EvidenceBlocked('funding_rate_identity_conflict')
                    rates[at]=copy.deepcopy(row)
                if len(result)>=1000:
                    last=max((int(row['fundingTime']) for row in result),default=left-1)
                    if not left<=last<=right:
                        raise EvidenceBlocked('published_funding_rate_pagination_unproven')
                    windows.append(dict(start_ms=left,end_ms=last+1,requested_end_ms_inclusive=right,page_complete=True,available_at=received,returned_count=len(result),response_sha256=canonical(result)[1]))
                    left=last+1
                else:
                    windows.append(dict(start_ms=left,end_ms=right+1,requested_end_ms_inclusive=right,page_complete=True,available_at=received,returned_count=len(result),response_sha256=canonical(result)[1]))
                    left=right+1
            published[symbol]=[rates[key] for key in sorted(rates)]
            published_coverage[symbol]=windows
        snapshot['funding_publication']=dict(forecasts=forecasts,forecasts_ref=forecasts_ref,published_rates=published,published_coverage=published_coverage,funding_info=info,available_at=self._now())

    async def _fill_rows(self,fetch,start_ms,end_ms,snapshot):
        rows=[dict(row) for row in await fetch('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND trade_time_utc>=$2 AND trade_time_utc<=$3',self.account,datetime.fromtimestamp(start_ms/1000,timezone.utc),datetime.fromtimestamp(end_ms/1000,timezone.utc))]
        seen={(row['symbol'],row['trade_id']) for row in rows}
        for interval in snapshot.get('extended_fill_coverage',()):
            additional=await fetch('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=$2 AND trade_time_utc>=$3 AND trade_time_utc<=$4',self.account,interval['symbol'],datetime.fromtimestamp(interval['start_ms']/1000,timezone.utc),datetime.fromtimestamp(end_ms/1000,timezone.utc))
            for row in additional:
                if (row['symbol'],row['trade_id']) not in seen:
                    rows.append(dict(row)); seen.add((row['symbol'],row['trade_id']))
        return rows

    def _require_fill_coverage(self, cursors, bound, collection_start, symbol, error_code):
        """私有守卫：若 [bound, collection_start) 早于 API 采集起点，用连续采集器游标证明覆盖。

        两处重复守卫块（_opening_fill_prefixes / _new_coin_lifecycle）收敛于此。
        cursors 可为 None → 内部转空列表保持 coverage_watermark 签名安全。
        collection_start 为 None 时直接跳过（PM 账户无独立连续采集器，
        由 HRS 自身游标保持全量历史覆盖，不收敛 API 起点）。
        水位不足则抛 EvidenceBlocked(error_code)。
        """
        if collection_start is None:
            return
        if bound >= collection_start:
            return
        watermark = coverage_watermark(
            cursors or [], self.account, bound, collection_start,
            FILL_SOURCES, None, symbol,
        )
        if watermark < collection_start:
            raise EvidenceBlocked(error_code)

    async def _opening_fill_prefixes(self, snapshot, start_ms, end_ms, collection_start):
        """Prove actual zero-to-current paths, not protection-manager ownership.

        If the current-period stream begins with an already-open position, use
        retained exact entry identities and signed order creation times to fetch
        the necessary earlier COMPLETE fill prefix. Income credit boundaries do
        not move. A missing entry/prefix leaves the later path check blocked.

        API 采集起点收敛：对每个 preperiod symbol 的 export_fills 循环只从
        max(left, collection_start) 开始发 API；更早 [bound, collection_start) 区间
        用 coverage_watermark 读游标水位证明覆盖，不足则抛既有
        EvidenceBlocked('opening_fill_prefix_coverage_missing')。
        """
        if not isinstance(snapshot['inventory'],list) or not isinstance(snapshot['independent'],list):
            raise EvidenceBlocked('opening_path_inventory_missing')
        current={row['symbol']:number(row['positionAmt'],'opening_path_current_quantity') for row in snapshot['inventory'] if number(row['positionAmt'],'opening_path_current_quantity')!=0}
        independent={row['symbol']:number(row['positionAmt'],'opening_path_independent_quantity') for row in snapshot['independent'] if number(row['positionAmt'],'opening_path_independent_quantity')!=0}
        if current!=independent:raise EvidenceBlocked('opening_path_inventory_conflict')
        fills=await self._fill_rows(self.db.fetch_all,start_ms,end_ms,snapshot)
        totals={}
        for row in fills:
            if row['side'] not in ('BUY','SELL'):raise EvidenceBlocked('opening_path_fill_side_missing')
            totals[row['symbol']]=totals.get(row['symbol'],Decimal(0))+number(row['qty'],'opening_path_fill_quantity',positive=True)*(1 if row['side']=='BUY' else -1)
        needed=[symbol for symbol in set(totals)|set(current) if totals.get(symbol,Decimal(0))!=current.get(symbol,Decimal(0))]
        proofs=[]
        classic = getattr(self.api, 'use_unified_account', True) is False
        cutover = account_cutover_ms(self.account)
        # 覆盖证明用到的游标：先 restore PM 前缀缩小 needed，再预取游标。
        # 经典（cutover 非 None）用 cutover 作下界——bound 已 clamp >= cutover，
        # 而 start_ms 可能比 cutover 晚很多天，会把 covered_until < start_ms 但 >= cutover 的
        # 早期游标行过滤掉，导致水位接不上；PM 保持 start_ms（保守下界）。
        if classic and cutover is not None and needed:
            # PM may have proved an entry before this segment's source window.
            restored = await self._restore_pm_fill_prefixes(snapshot, start_ms, cutover, needed)
            needed = set(needed) - restored
        _cursor_lower = cutover if (classic and cutover is not None) else start_ms
        cursors = await self.db.fetch_all(
            _CURSOR_COVERAGE_SQL, self.account, _cursor_lower,
        ) if needed else []
        for symbol in sorted(needed):
            candidates=await self.db.fetch_all("SELECT id,account_id,strategy,symbol,order_id,side,order_type,executed_at FROM trading.trade_records WHERE symbol=$1 AND (account_id=$2 OR account_id IS NULL) AND order_type IN ('LIMIT','MARKET') AND order_id IS NOT NULL AND realized_pnl IS NULL AND executed_at<=$3 ORDER BY executed_at DESC,id DESC",symbol,self.account,datetime.fromtimestamp(start_ms/1000,timezone.utc).astimezone(SHANGHAI).replace(tzinfo=None))
            if classic:
                candidates = [row for row in candidates if row['account_id'] == self.account
                              and order_epoch(row['executed_at'], cutover) == 'classic']
            attempted=set()
            for row in candidates:
                identity=str(row['order_id'])
                if identity in attempted:continue
                attempted.add(identity)
                group=[item for item in candidates if str(item['order_id'])==identity]
                choices={item['strategy'] for item in group};sides={item['side'] for item in group}
                if len(choices)!=1 or None in choices or len(sides)!=1 or not sides<={'BUY','SELL'}:
                    raise EvidenceBlocked('preperiod_entry_owner_conflict')
                response=await self.api.get_order(symbol,int(identity))
                if (not isinstance(response,dict) or str(response.get('orderId'))!=identity or response.get('symbol')!=symbol
                        or {response.get('side')}!=sides or response.get('status')!='FILLED' or response.get('reduceOnly') is not False
                        or response.get('time') is None or number(response.get('executedQty'),'preperiod_entry_executed')<=0):
                    continue
                created = int(response['time'])
                if classic and created < cutover:
                    continue
                left = max(created - 1, cutover) if classic else created - 1
                if left >= start_ms:continue
                proof=dict(account_id=self.account,symbol=symbol,order_id=identity,strategy=next(iter(choices)),
                    source_kind='authenticated_exchange_order_and_durable_record',executed_at=datetime.fromtimestamp(int(response['time'])/1000,timezone.utc),source_ids=[str(item['id']) for item in group],
                    source_rows=[dict(table='trading.trade_records',row={key:(value.isoformat() if isinstance(value,datetime) else value) for key,value in dict(item).items()}) for item in group],
                    response={key:response.get(key) for key in ('orderId','symbol','side','status','time','updateTime','executedQty','origQty','reduceOnly')},available_at=self._now())
                proofs.append(proof)
                bound=left;windows=[]
                # 若建仓起点早于 API 采集起点：先用连续采集器游标证明覆盖
                self._require_fill_coverage(
                    cursors, bound, collection_start, symbol,
                    'opening_fill_prefix_coverage_missing',
                )
                exporter=ExecutionFactExporter(self.account,self.api,_FreshSink(self.db,write_cursors=not classic))
                last = min(end_ms+1,cutover-1) if not classic and cutover is not None else end_ms+1
                # export_fills 循环只对 [max(left, collection_start), last) 发 API；
                # collection_start 为 None（PM 路径）时不收敛，直接从 left 开始
                api_left = max(left, collection_start) if collection_start is not None else left
                while api_left<=end_ms:
                    right=min(api_left+7*24*3600*1000,last)
                    page=await exporter.export_fills(symbol,api_left,right)
                    if page.errors or not page.page_complete:raise EvidenceBlocked('opening_fill_prefix_coverage_missing')
                    windows.append(dict(symbol=symbol,start_ms=api_left,end_ms=right,page_complete=True))
                    if right >= end_ms:
                        break
                    api_left=right
                prefix=await self.db.fetch_all('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=$2 AND trade_time_utc>=$3 AND trade_time_utc<=$4',self.account,symbol,datetime.fromtimestamp(bound/1000,timezone.utc),datetime.fromtimestamp(end_ms/1000,timezone.utc))
                entry_filled=sum((number(item['qty'],'opening_prefix_entry_quantity',positive=True) for item in prefix if str(item['order_id'])==identity),Decimal(0))
                if entry_filled!=number(response['executedQty'],'opening_prefix_entry_executed'):
                    raise EvidenceBlocked('opening_entry_full_fill_proof_missing')
                net=sum((number(item['qty'],'opening_prefix_quantity',positive=True)*(1 if item['side']=='BUY' else -1) for item in prefix),Decimal(0))
                if net==current.get(symbol,Decimal(0)):
                    snapshot.setdefault('extended_fill_coverage',[]).append(dict(symbol=symbol,start_ms=bound,end_ms=end_ms,source_coverage=windows,verified_start_quantity='0',available_at=self._now()))
                    break
        snapshot['preperiod_order_proofs']=proofs

    async def _last_pm_evidence(self, cutover):
        boundary = datetime.fromtimestamp(cutover / 1000, timezone.utc)
        row = await self.db.fetch_one(f"""
            SELECT e.evidence_sha256, {equity_payload_sql('e')} FROM trading.hrs_equity_evidence e
            JOIN trading.hrs_equity_segment s USING(account_id,segment_id)
            WHERE e.account_id=$1 AND e.as_of<$2 AND e.available_at<$2
                AND e.payload->'result' ? 'ledger_version'
            ORDER BY e.as_of DESC,e.available_at DESC LIMIT 1
        """, self.account, boundary)
        if not row:
            return None
        doc = json.loads(row['payload']) if isinstance(row['payload'], str) else row['payload']
        if (canonical(doc)[1] != row['evidence_sha256'] or doc['account_id'] != self.account
                or doc.get('source_collection',{}).get('complete') is not True
                or doc.get('source_collection',{}).get('gaps') != []):
            raise EvidenceBlocked('archived_pm_owner_evidence_changed')
        return row['evidence_sha256'], doc

    @staticmethod
    def _fill_signatures(rows):
        # Collection time can advance on an idempotent reread.
        return {canonical({k:v for k,v in row.items() if k not in ('fetched_at','order_epoch')})[1] for row in rows}

    async def _restore_pm_fill_prefixes(self, snapshot, start_ms, cutover, needed):
        archive = await self._last_pm_evidence(cutover)
        if archive is None:
            return set()
        digest, doc = archive
        restored = set()
        for interval in doc['capture'].get('extended_fill_coverage', ()):
            symbol, bound = interval['symbol'], interval['start_ms']
            if symbol not in needed or bound >= start_ms:
                continue
            covered = bound
            for window in sorted(interval['source_coverage'], key=lambda row: row['start_ms']):
                if (window['symbol'] != symbol or window.get('page_complete') is not True
                        or window['start_ms'] > covered):
                    break
                covered = max(covered, window['end_ms'])
            if covered < start_ms or start_ms > cutover:
                raise EvidenceBlocked('archived_pm_opening_coverage_incomplete')
            left, right = (datetime.fromtimestamp(t/1000,timezone.utc) for t in (bound,start_ms))
            saved = [row for row in doc['fills'] if row['symbol'] == symbol
                     and left <= datetime.fromisoformat(row['trade_time_utc']) < right]
            snapshot.setdefault('extended_fill_coverage',[]).append(dict(
                interval, pm_evidence_sha256=digest,
                pm_prefix_sha256=canonical(sorted(self._fill_signatures(saved)))[1]))
            restored.add(symbol)
        return restored

    async def _archived_pm_owners(self, fills, missing, cutover):
        """Replay the last PM valuation's signed proofs only for exactly the retained fills."""
        prior_fills = [row for row in fills if order_epoch(row['trade_time_utc'], cutover) == 'pm']
        needed = {(s, oid) for s, oid, mode in missing if mode == 'pm'}
        if not needed:
            return []
        archive = await self._last_pm_evidence(cutover)
        if archive is None:
            return []
        digest, doc = archive
        result = []
        for proof in doc['capture'].get('authenticated_order_owners', ()):
            key = (proof['symbol'], str(proof['order_id']))
            if key not in needed or proof['account_id'] != self.account:
                continue
            def matches(item):
                return (item['symbol'], str(item['order_id'])) == key
            saved = [item for item in doc['fills'] if matches(item)]
            live = [item for item in prior_fills if matches(item)]
            if self._fill_signatures(saved) != self._fill_signatures(live):
                raise EvidenceBlocked('archived_pm_owner_fill_changed')
            result.append(dict(proof, executed_at=live[0]['trade_time_utc'],
                               pm_evidence_sha256=digest,
                               pm_fill_sha256=canonical(sorted(self._fill_signatures(saved)))[1]))
        return result

    async def _pm_link_sources(self, fetch, fetch_one, symbol, algo):
        sources = []
        for table in ('btc_eth.condition_orders', 'public.condition_orders'):
            exists = await fetch_one('SELECT to_regclass($1) AS name', table)
            if exists and exists['name']:
                rows = await fetch(f'SELECT id,strategy_name,account_id,symbol,algo_id FROM {table} '
                                   'WHERE symbol=$1 AND algo_id=$2 AND (account_id=$3 OR account_id IS NULL) '
                                   'AND ($4::bigint IS NULL OR created_at IS NULL OR created_at < '
                                   'to_timestamp($4::double precision/1000)::timestamp) ORDER BY id',
                                   symbol, int(algo), self.account, account_cutover_ms(self.account))
                sources.extend(dict(table=table,row=dict(r)) for r in rows)
        return sources

    async def _authenticate_order_owners(self, snapshot, start_ms, end_ms, collection_start=None):
        fills=await self._fill_rows(self.db.fetch_all,start_ms,end_ms,snapshot)
        native=await self.db.fetch_all('SELECT account_id,symbol,order_id,strategy,executed_at FROM trading.trade_records WHERE account_id=$1 AND order_id IS NOT NULL',self.account)
        native = list(native)
        classic = getattr(self.api, 'use_unified_account', True) is False
        cutover = account_cutover_ms(self.account)
        known=order_owners(self.account,native+snapshot.get('preperiod_order_proofs',[]))
        missing = {order_key(self.account,f) for f in fills if order_key(self.account,f) not in known}
        proofs=list(snapshot.get('preperiod_order_proofs',()))
        if classic and cutover is not None:
            proofs.extend(await self._archived_pm_owners(fills, missing, cutover))
        live_mode = 'classic' if classic else 'pm'
        missing = {(symbol, oid) for symbol, oid, mode in missing if mode == live_mode}
        if missing:
            identifiers=sorted({identity for _,identity in missing})
            legacy=await self.db.fetch_all('SELECT id,account_id,symbol,order_id,strategy,side,executed_at FROM trading.trade_records WHERE order_id=ANY($1::text[]) AND (account_id=$2 OR account_id IS NULL)',identifiers,self.account)
            evidence_table=await self.db.fetch_one("SELECT to_regclass('trading.order_strategy_evidence') AS name")
            linked=[]
            if evidence_table and evidence_table['name']:
                linked=await self.db.fetch_all("SELECT symbol,order_id,strategy,source_kind,evidence FROM trading.order_strategy_evidence WHERE account_id=$1 AND order_id=ANY($2::bigint[])",self.account,[int(item) for item in identifiers])
            retained=[]
            table=await self.db.fetch_one("SELECT to_regclass('btc_eth.condition_orders') AS name")
            if not classic and table and table['name']:
                retained=await self.db.fetch_all('SELECT id,strategy_name,account_id,symbol,algo_id,order_id,order_type,status,created_at,updated_at FROM btc_eth.condition_orders WHERE symbol=ANY($1::text[]) AND (account_id=$2 OR account_id IS NULL) ORDER BY created_at DESC NULLS LAST,id DESC',sorted({symbol for symbol,_ in missing}),self.account)
            algo_responses={}
            for symbol,identity in sorted(missing):
                matched = [f for f in fills if order_key(self.account,f) == (symbol,identity,live_mode)]
                fill_at = matched[0].get('trade_time_utc')
                if cutover is not None and order_epoch(fill_at,cutover) != ('classic' if classic else 'pm'):
                    continue
                cache=self._order_source_cache.get((symbol,identity,live_mode))
                candidates=[row for row in legacy if row['symbol']==symbol and str(row['order_id'])==identity
                            and (not classic or row['account_id']==self.account)
                            and order_epoch(row.get('executed_at'), cutover)==order_epoch(fill_at, cutover)]
                owners={row['strategy'] for row in candidates}
                if (cache and cache['source_kind']=='authenticated_exchange_order_and_durable_record'
                        and owners=={cache['strategy']} and {str(row['id']) for row in candidates}==set(cache['source_ids'])
                        and {row['side'] for row in candidates}=={cache['response']['side']}):
                    proofs.append(cache)
                    continue
                expected_sides={row['side'] for row in matched}
                proof=None
                try:
                    if len(owners)==1 and None not in owners:
                        response=await self.api.get_order(symbol,int(identity))
                        if (isinstance(response,dict) and str(response.get('orderId'))==identity and response.get('symbol')==symbol
                                and expected_sides=={response.get('side')} and {row['side'] for row in candidates}==expected_sides
                                and (cutover is None or (int(response['time']) >= cutover) == classic)):
                            proof=dict(account_id=self.account,symbol=symbol,order_id=identity,strategy=next(iter(owners)),
                                source_kind='authenticated_exchange_order_and_durable_record',source_ids=[str(row['id']) for row in candidates],
                                response={key:response.get(key) for key in ('orderId','symbol','side','status','time','updateTime')},available_at=self._now())
                    if proof is None:
                        for link in linked:
                            if link['symbol']!=symbol or str(link['order_id'])!=identity or link['source_kind']!=('classic_algo_link' if classic else 'pm_algo_link'):
                                continue
                            details=json.loads(link['evidence']) if isinstance(link['evidence'],str) else link['evidence']
                            algo=details.get('algo_id')
                            if algo is None:
                                continue
                            if classic:
                                condition = await self.db.fetch_all("SELECT id,strategy AS strategy_name FROM trading.trade_records WHERE account_id=$1 AND symbol=$2 AND algo_id=$3 AND order_type='CONDITIONAL_ORDER' AND side=ANY($4::text[]) AND executed_at>=timezone('Asia/Shanghai',to_timestamp($5::bigint/1000.0))",
                                    self.account,symbol,str(algo),list(expected_sides),cutover)
                            else:
                                sources = await self._pm_link_sources(self.db.fetch_all, self.db.fetch_one, symbol, algo)
                                condition = [source['row'] for source in sources]
                            choices={row['strategy_name'] for row in condition}
                            if len(choices) > 1:
                                raise EvidenceBlocked('authenticated_condition_owner_conflict')
                            response=await self.api.get_algo_order(algo_id=int(algo))
                            if (len(choices)==1 and choices=={link['strategy']} and isinstance(response,dict)
                                    and str(response.get('algoId'))==str(algo) and str(response.get('actualOrderId'))==identity
                                    and response.get('symbol')==symbol and expected_sides=={response.get('side')}
                                    and response.get('algoStatus') in ('TRIGGERED','FINISHED')
                                    and (cutover is None or (int(response['createTime']) >= cutover) == classic)):
                                proof=dict(account_id=self.account,symbol=symbol,order_id=identity,strategy=next(iter(choices)),
                                    source_kind='authenticated_classic_algo_link_and_durable_owner' if classic else 'authenticated_pm_algo_link_and_durable_owner',source_ids=[str(row['id']) for row in condition],
                                    response={key:response.get(key) for key in ('algoId','actualOrderId','symbol','side','algoStatus','createTime')},available_at=self._now())
                                if not classic:
                                    proof['source_rows'] = sources
                                break
                except EvidenceBlocked:
                    raise
                except Exception:
                    # A method label, cached digest, API failure or ambiguous link
                    # is never promoted to ownership. The shared reader will deny.
                    proof=None
                if proof is None:
                    # Explicit approved legacy table, independently authenticated
                    # PM child link. No symbol-wide ownership inference and no
                    # order_strategy_evidence backfill is performed.
                    for row in retained:
                        if row['symbol']!=symbol or row['algo_id'] is None:
                            continue
                        group=[item for item in retained if item['symbol']==symbol and item['algo_id']==row['algo_id']]
                        choices={item['strategy_name'] for item in group}
                        if len(choices)!=1 or not choices<={'btc_eth','btc_eth_aggressive','hrs','new_coin'}:
                            continue
                        algo=int(row['algo_id'])
                        if algo not in algo_responses:
                            try:
                                algo_responses[algo]=(await self.api.get_algo_order(algo_id=algo),self._now())
                            except Exception:
                                algo_responses[algo]=(None,self._now())
                        response,available=algo_responses[algo]
                        if (not isinstance(response,dict) or str(response.get('algoId'))!=str(algo)
                                or str(response.get('actualOrderId'))!=identity or response.get('symbol')!=symbol
                                or expected_sides!={response.get('side')} or response.get('algoStatus')!='FINISHED'):
                            continue
                        source_rows=[dict(table='btc_eth.condition_orders',row={key:(value.isoformat() if isinstance(value,datetime) else value) for key,value in dict(item).items()}) for item in group]
                        proof=dict(account_id=self.account,symbol=symbol,order_id=identity,strategy=next(iter(choices)),
                            source_kind='authenticated_retained_pm_condition_owner',source_ids=[str(item['id']) for item in group],source_rows=source_rows,
                            response={key:response.get(key) for key in ('algoId','actualOrderId','symbol','side','algoStatus','quantity')},available_at=available)
                        break
                if proof:
                    proof['executed_at'] = fill_at
                    self._order_source_cache[(symbol,identity,live_mode)]=proof
                    proofs.append(proof)
        snapshot['authenticated_order_owners']=proofs
        if not classic:
            await self._new_coin_lifecycle(snapshot, start_ms, end_ms, native, proofs, collection_start)

    async def _new_coin_lifecycle(self, snapshot, start_ms, end_ms, native, proofs, collection_start=None):
        """Extend fill proof only; current-allocation income starts unchanged.

        Exact retained new_coin entry identity + signed order establishes its
        owner. Complete fills from its actual creation time and current account
        inventory establish a zero lower bound. Only authenticated reduce-only
        closes of the unique owned position may inherit that owner.

        API 采集起点收敛：对每个 new_coin symbol 的 export_fills 循环只从
        max(left, collection_start) 开始发 API；更早 [bound, collection_start) 用
        coverage_watermark 读游标水位证明覆盖，不足则抛既有
        EvidenceBlocked('legacy_lifecycle_fill_collection_incomplete')。
        """
        if not all(key in snapshot for key in ('inventory','independent')):
            return
        owners=order_owners(self.account,native+proofs)
        current_fills=await self.db.fetch_all('SELECT symbol,order_id,trade_time_utc FROM trading.execution_fact_fill WHERE account_id=$1 AND trade_time_utc>=$2 AND trade_time_utc<=$3',self.account,datetime.fromtimestamp(start_ms/1000,timezone.utc),datetime.fromtimestamp(end_ms/1000,timezone.utc))
        missing={row['symbol'] for row in current_fills if owners.get(order_key(self.account,row)) is None}
        if not missing:
            return
        table=await self.db.fetch_one("SELECT to_regclass('new_coin.orders') AS name")
        if not table or not table['name']:
            return
        sources=await self.db.fetch_all("SELECT id,order_id,symbol,strategy,side,type,quantity,status,created_at FROM new_coin.orders WHERE symbol=ANY($1::text[]) AND strategy='new_coin'",sorted(missing))
        # 若有 symbol 需要覆盖早于 collection_start 的区间，提前读一次游标（共享）
        classic = getattr(self.api, 'use_unified_account', True) is False
        cutover = account_cutover_ms(self.account)
        cursors = None
        if collection_start is not None:
            # 经典（cutover 非 None）用 cutover 下界，PM 保持 start_ms——
            # bound 已 clamp >= cutover，start_ms 可能比 cutover 晚很多天导致游标行被过滤
            _cursor_lower = cutover if (classic and cutover is not None) else start_ms
            cursors = await self.db.fetch_all(
                _CURSOR_COVERAGE_SQL, self.account, _cursor_lower,
            )
        for symbol in sorted({row['symbol'] for row in sources}):
            entries=[]
            for row in sources:
                if row['symbol']!=symbol or row['order_id'] is None or row['side'] not in ('BUY','SELL'):
                    continue
                response=await self.api.get_order(symbol,int(row['order_id']))
                if (not isinstance(response,dict) or str(response.get('orderId'))!=str(row['order_id'])
                        or response.get('symbol')!=symbol or response.get('side')!=row['side'] or response.get('status')!='FILLED'
                        or response.get('reduceOnly') is not False or response.get('time') is None
                        or number(response.get('executedQty'),'legacy_entry_executed')!=number(row['quantity'],'legacy_entry_quantity',positive=True)):
                    continue
                source_row={key:(value.isoformat() if isinstance(value,datetime) else value) for key,value in dict(row).items()}
                entries.append(dict(account_id=self.account,symbol=symbol,order_id=str(row['order_id']),strategy='new_coin',
                    executed_at=datetime.fromtimestamp(int(response['time'])/1000,timezone.utc),
                    source_kind='authenticated_legacy_new_coin_entry',source_ids=[str(row['id'])],source_rows=[dict(table='new_coin.orders',row=source_row)],
                    response={key:response.get(key) for key in ('orderId','symbol','side','status','reduceOnly','executedQty','origQty','time')},available_at=self._now()))
            if not entries:
                continue
            left=min(int(row['response']['time'])-1 for row in entries)
            if left>end_ms:
                raise EvidenceBlocked('legacy_entry_after_observation')
            bound=left
            # 若建仓起点早于 API 采集起点：先用连续采集器游标证明覆盖
            if collection_start is not None:
                self._require_fill_coverage(
                    cursors, bound, collection_start, symbol,
                    'legacy_lifecycle_fill_collection_incomplete',
                )
            exporter=ExecutionFactExporter(self.account,self.api,_FreshSink(self.db,write_cursors=not classic))
            coverage=[]
            last = min(end_ms+1,cutover-1) if cutover is not None else end_ms+1
            # export_fills 循环只对 [max(left, collection_start), last) 发 API
            api_left = max(left, collection_start) if collection_start is not None else left
            while api_left<=end_ms:
                right=min(api_left+7*24*3600*1000,last)
                result=await exporter.export_fills(symbol,api_left,right)
                if result.errors or not result.page_complete:
                    raise EvidenceBlocked('legacy_lifecycle_fill_collection_incomplete')
                coverage.append(dict(symbol=symbol,start_ms=api_left,end_ms=right,page_complete=True))
                if right >= end_ms:
                    break
                api_left=right
            interval_fills=[dict(row) for row in await self.db.fetch_all('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=$2 AND trade_time_utc>=$3 AND trade_time_utc<=$4',self.account,symbol,datetime.fromtimestamp(bound/1000,timezone.utc),datetime.fromtimestamp(end_ms/1000,timezone.utc))]
            for entry in entries:
                actual=sum((number(row['qty'],'legacy_entry_fill_quantity',positive=True) for row in interval_fills if str(row['order_id'])==entry['order_id']),Decimal(0))
                if actual!=number(entry['response']['executedQty'],'legacy_entry_executed'):
                    raise EvidenceBlocked('legacy_entry_full_fill_proof_missing')
            known=native+proofs+entries
            signed={}
            availability={}
            choices=order_owners(self.account,known)
            for row in interval_fills:
                if order_key(self.account,row) not in choices and row['order_id'] not in signed:
                    signed[row['order_id']]=await self.api.get_order(symbol,int(row['order_id']))
                    availability[row['order_id']]=self._now()
            quantities=[]
            for inventory in (snapshot['inventory'],snapshot['independent']):
                if not isinstance(inventory,list):
                    raise EvidenceBlocked('legacy_current_inventory_missing')
                matches=[row for row in inventory if row.get('symbol')==symbol]
                if len(matches)>1 or any(row.get('positionSide','BOTH')!='BOTH' for row in matches):
                    raise EvidenceBlocked('legacy_current_inventory_ambiguous')
                quantities.append(number(matches[0]['positionAmt'],'legacy_current_quantity') if matches else Decimal(0))
            if quantities[0]!=quantities[1]:
                raise EvidenceBlocked('legacy_current_inventory_conflict')
            inherited=certify_reduce_only_lifecycle(self.account,symbol,quantities[0],interval_fills,known,signed,
                datetime.fromtimestamp(bound/1000,timezone.utc),snapshot['captured_at'],coverage_complete=True)
            for proof in inherited:
                proof['available_at']=availability[int(proof['order_id'])]
                proof['opening_owner_proofs']=entries
                proof['source_coverage']=coverage
            for proof in (*entries, *inherited):
                proof['executed_at'] = next(row['trade_time_utc'] for row in interval_fills
                    if str(row['order_id']) == proof['order_id'])
                proofs.append(proof)
            snapshot.setdefault('extended_fill_coverage',[]).append(dict(symbol=symbol,start_ms=bound,end_ms=end_ms,source_coverage=coverage))
        snapshot['authenticated_order_owners']=proofs

    async def _historical_marks(self,bootstrap,snapshot):
        snapshot['historical_mark_bars']={}
        if bootstrap is None:
            return
        raw=await self.db.fetch_one('SELECT ledger_state FROM trading.hrs_loss_gate_state WHERE account_id=$1',self.account)
        if raw is None:
            return
        ledger=json.loads(raw['ledger_state']) if isinstance(raw['ledger_state'],str) else raw['ledger_state']
        last=datetime.fromisoformat(ledger['as_of'])
        boundary=datetime.combine(last.astimezone(SHANGHAI).date()+timedelta(days=1),time.min,SHANGHAI)
        points=[]
        while boundary<snapshot['captured_at']:
            points.append(boundary)
            boundary+=timedelta(days=1)
        rolling=snapshot['captured_at']-timedelta(days=30)
        if rolling>=bootstrap['inception']:
            points.append(rolling)
        opening=json.loads(bootstrap['opening_evidence']) if isinstance(bootstrap['opening_evidence'],str) else bootstrap['opening_evidence']
        current_from = snapshot.get('current_path_from', bootstrap['inception'])
        symbols=set(snapshot['local'])
        if not snapshot.get('current_path_from'):
            symbols.update(row['symbol'] for row in opening.get('opening_inventory',()) if row['strategy']=='hrs')
        rows=await self.db.fetch_all("SELECT DISTINCT symbol FROM trading.trade_records WHERE account_id=$1 AND strategy='hrs' AND executed_at>=$2",self.account,current_from.astimezone(SHANGHAI).replace(tzinfo=None))
        symbols.update(row['symbol'] for row in rows if row.get('symbol'))
        for point in points:
            for symbol in sorted(symbols):
                key=f'{symbol}:{int(point.timestamp()*1000)}'
                if key not in self._mark_bar_cache:
                    start=(int(point.timestamp()*1000)//60000)*60000-60000
                    bars=await self.api._request('GET','/fapi/v1/markPriceKlines',params=dict(symbol=symbol,interval='1m',startTime=start,endTime=start+59999,limit=1),signed=False)
                    if not isinstance(bars,list) or len(bars)!=1 or not isinstance(bars[0],list) or len(bars[0])<7:
                        raise EvidenceBlocked('historical_mark_bar_unavailable')
                    if int(bars[0][0])!=start or int(bars[0][6])!=start+59999:
                        raise EvidenceBlocked('historical_mark_bar_identity_conflict')
                    number(bars[0][4],'historical_mark_price',positive=True)
                    self._mark_bar_cache[key]=dict(bar=bars[0],available_at=self._now(),source='/fapi/v1/markPriceKlines')
                snapshot['historical_mark_bars'][key]=self._mark_bar_cache[key]

        if snapshot.get('current_path_from'):
            # The approved PM prefix stays incomplete. A new *classic* gap can
            # only be repaired with its own signed fills and closed mark bars.
            try:
                await asyncio.wait_for(self._prepare_accepted_live_gap(bootstrap,snapshot),timeout=30)
            except (EvidenceBlocked,asyncio.TimeoutError) as exc:
                snapshot['accepted_live_gap']=dict(status='blocked',reason=str(exc) or type(exc).__name__)
            return
        try:
            await asyncio.wait_for(self._prepare_automatic_history(bootstrap,snapshot),timeout=30)
        except (EvidenceBlocked,asyncio.TimeoutError) as exc:
            snapshot['automatic_history_gap']=dict(status='blocked',reason=str(exc) or type(exc).__name__)

    async def _prepare_automatic_history(self,bootstrap,snapshot):
        if not self.allow_inception:return
        async with self.db.pool.acquire() as connection:
            async with connection.transaction(isolation='repeatable_read',readonly=True):
                projection=await connection.fetchrow("SELECT ready FROM trading.strategy_equity_gate WHERE account_id=$1 AND strategy_id='hrs'",self.account)
                if projection is None or projection['ready']:return
                stored=await connection.fetchrow('SELECT version,ledger_state FROM trading.hrs_loss_gate_state WHERE account_id=$1',self.account)
                ledger=ledger_from_dict(json.loads(stored['ledger_state']) if isinstance(stored['ledger_state'],str) else stored['ledger_state'])
                if snapshot['captured_at']-ledger.inception>=timedelta(days=30):return
                points=await effective_checkpoints(connection,self.account,ledger.segment_id)
                parent=await connection.fetchrow(f"""SELECT evidence_sha256,as_of,available_at,{equity_payload_sql()} FROM trading.hrs_equity_evidence
                    WHERE account_id=$1 AND segment_id=$2 AND as_of=$3 AND payload->'result'->>'ledger_version'=$4
                    ORDER BY available_at DESC LIMIT 1""",self.account,ledger.segment_id,ledger.as_of,str(stored['version']))
                if parent is None:raise EvidenceBlocked('history_gap_automatic_parent_missing')
                payload=json.loads(parent['payload']) if isinstance(parent['payload'],str) else parent['payload']
                if (canonical(payload)[1]!=parent['evidence_sha256'] or payload.get('account_id')!=self.account
                        or payload.get('source_collection',{}).get('complete') is not True
                        or payload.get('source_collection',{}).get('gaps')
                        or payload.get('income_report',{}).get('id_match_and_coverage_complete') is not True
                        or parent['available_at']>self._now()):
                    raise EvidenceBlocked('history_gap_automatic_parent_invalid')
                fills=copy.deepcopy(payload['fills'])
                for fill in fills:fill['trade_time_utc']=datetime.fromisoformat(fill['trade_time_utc'])
                anchor=json.loads(bootstrap['opening_evidence']) if isinstance(bootstrap['opening_evidence'],str) else bootstrap['opening_evidence']
                gaps=plan_event_gaps(self.account,ledger,points,fills,payload['order_owners'],anchor.get('opening_inventory',()))
        if not gaps:return
        receipts=[];items=[]
        for gap in gaps:
            first,last=mark_scope(datetime.fromisoformat(gap['left']),datetime.fromisoformat(gap['right']),event_aware=True)
            start=int(first.timestamp())*1000
            end=int(last.timestamp())*1000
            bars={}
            for symbol in gap['symbols']:
                params=dict(symbol=symbol,interval='1m',startTime=start,endTime=end-1,limit=128)
                requested=self._now()
                response=await self.api._request('GET',BAR_SOURCE,params=params,signed=False)
                received=self._now()
                if (not isinstance(response,list) or len(response)!=(end-start)//60000
                        or any(not isinstance(bar,list) or len(bar)<7 or bar[0]!=start+i*60000 or bar[6]!=start+(i+1)*60000-1
                            or bar[6]>=int(requested.timestamp()*1000) for i,bar in enumerate(response))):
                    raise EvidenceBlocked('history_gap_automatic_mark_response_invalid')
                bars[symbol]=response
                receipts.append(dict(source=BAR_SOURCE,params=params,requested_at=requested,received_at=received,
                    response_sha256=canonical(response)[1]))
            items.append(dict(left=gap['left'],right=gap['right'],bars=bars))
        snapshot['automatic_history_gap']=dict(status='complete',profile=EVENT_GAP_KIND,parent_ledger_version=stored['version'],
            parent_evidence_sha256=parent['evidence_sha256'],parent_available_at=parent['available_at'],
            account=self.account,segment=ledger.segment_id,available_at=self._now().isoformat(),gaps=items,http_receipts=receipts)

    async def _prepare_accepted_live_gap(self, bootstrap, snapshot):
        stored=await self.db.fetch_one('SELECT version,segment_id,ledger_state FROM trading.hrs_loss_gate_state WHERE account_id=$1',self.account)
        if stored is None or stored['segment_id']!=bootstrap['segment_id']:
            raise EvidenceBlocked('accepted_live_gap_parent_missing')
        ledger=json.loads(stored['ledger_state']) if isinstance(stored['ledger_state'],str) else stored['ledger_state']
        left=datetime.fromisoformat(ledger['as_of'])
        right=snapshot['captured_at']
        if right-left<=timedelta(seconds=120):
            return
        parent=await self.db.fetch_one(f"""SELECT evidence_sha256,available_at,{equity_payload_sql()} FROM trading.hrs_equity_evidence
            WHERE account_id=$1 AND segment_id=$2 AND as_of=$3 AND payload->'result'->>'ledger_version'=$4
            ORDER BY available_at DESC LIMIT 1""",self.account,stored['segment_id'],left,str(stored['version']))
        if parent is None:
            raise EvidenceBlocked('accepted_live_gap_parent_evidence_missing')
        payload=json.loads(parent['payload']) if isinstance(parent['payload'],str) else parent['payload']
        if (canonical(payload)[1]!=parent['evidence_sha256'] or parent['available_at']>self._now()
                or payload.get('source_collection',{}).get('complete') is not True
                or payload.get('source_collection',{}).get('gaps')
                or payload.get('current_income_report',{}).get('account_coverage_complete') is not True):
            raise EvidenceBlocked('accepted_live_gap_parent_invalid')
        symbols=set(payload.get('capture',{}).get('local',{}))|set(snapshot['local'])
        rows=await self.db.fetch_all('''SELECT account_id,symbol,order_id,trade_time_utc FROM trading.execution_fact_fill
            WHERE account_id=$1 AND trade_time_utc>$2 AND trade_time_utc<=$3''',self.account,left,right)
        native=await self.db.fetch_all('''SELECT account_id,symbol,order_id,strategy,executed_at
            FROM trading.trade_records WHERE account_id=$1 AND order_id IS NOT NULL''',self.account)
        owners=order_owners(self.account,list(native)+list(snapshot.get('authenticated_order_owners',())))
        # 仅补充 HRS 的瞬时持仓；提交时仍以全账户成交检查未知归属与同币种冲突。
        symbols.update(row['symbol'] for row in rows if owners.get(order_key(self.account,row))=={'hrs'})
        first,end=mark_scope(left,right)
        count=(end-first)//timedelta(minutes=1)
        if not symbols or not 0<count*len(symbols)<=ACCEPTED_LIVE_MAX_BARS:
            raise EvidenceBlocked('accepted_live_gap_source_budget')
        bars={};receipts=[]
        for symbol in sorted(symbols):
            series=[]
            cursor=int(first.timestamp())*1000
            stop=int(end.timestamp())*1000
            while cursor<stop:
                page_end=min(stop,cursor+128*60000)
                params=dict(symbol=symbol,interval='1m',startTime=cursor,endTime=page_end-1,
                            limit=(page_end-cursor)//60000)
                requested=self._now()
                response=await self.api._request('GET',BAR_SOURCE,params=params,signed=False)
                received=self._now()
                if (not isinstance(response,list) or len(response)!=params['limit']
                        or any(not isinstance(bar,list) or len(bar)<7 or bar[0]!=cursor+i*60000
                            or bar[6]!=cursor+(i+1)*60000-1
                            or bar[6]>=int(requested.timestamp()*1000)
                            for i,bar in enumerate(response))):
                    raise EvidenceBlocked('accepted_live_gap_mark_response_invalid')
                series.extend(response)
                receipts.append(dict(source=BAR_SOURCE,params=params,requested_at=requested,
                    received_at=received,response_sha256=canonical(response)[1]))
                cursor=page_end
            bars[symbol]=series
        snapshot['accepted_live_gap']=dict(status='complete',profile=ACCEPTED_LIVE_GAP_KIND,
            parent_ledger_version=stored['version'],parent_evidence_sha256=parent['evidence_sha256'],
            account=self.account,segment=stored['segment_id'],available_at=self._now().isoformat(),
            gaps=[dict(left=left.isoformat(),right=right.isoformat(),symbols=sorted(symbols),bars=bars)],
            http_receipts=receipts)

    @asynccontextmanager
    async def _locked(self):
        phase='pool_acquire'
        try:
            async with self.db.pool.acquire() as connection:
                phase='income_session_lock'
                async with income_account_lock(connection, self.account):
                    # Session acquisition must precede BEGIN: a waiting SELECT inside
                    # repeatable-read freezes an old snapshot before the prior policy
                    # holder commits its reservation.
                    try:
                        phase='account_policy_session_lock'
                        await connection.execute("SELECT set_config('lock_timeout','5000ms',false)")
                        await connection.execute('SELECT pg_advisory_lock(hashtextextended($1,7183))',self.account)
                        phase='repeatable_read_begin'
                        async with connection.transaction(isolation='repeatable_read'):
                            key = int.from_bytes(hashlib.sha256(f'hrs-loss-gate:{self.account}'.encode()).digest()[:8], 'big', signed=True)
                            phase='loss_gate_xact_lock'
                            await connection.execute('SELECT pg_advisory_xact_lock($1)', key)
                            phase='income_integrity_check'
                            await require_income_integrity(connection, self.account)
                            phase='locked_commit'
                            yield connection
                    finally:
                        # An interrupted acquisition can still have obtained the
                        # session lock server-side. Always release it before pooling.
                        cleanup=asyncio.create_task(connection.execute(
                            'SELECT pg_advisory_unlock(hashtextextended($1,7183))',self.account))
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            await cleanup
                            raise
        except Exception as exc:
            # Bounded metadata only; preserve the original DB exception type.
            exc.hrs_equity_phase=phase
            raise

    async def _read_source(self, connection, start_ms, end_ms, snapshot):
        start = datetime.fromtimestamp(start_ms/1000, timezone.utc)
        end = datetime.fromtimestamp(end_ms/1000, timezone.utc)
        for proof in snapshot.get('authenticated_order_owners',()):
            if proof.get('source_kind')=='authenticated_exchange_order_and_durable_record':
                source=await connection.fetch('SELECT id,strategy,side,account_id,executed_at FROM trading.trade_records WHERE symbol=$1 AND order_id=$2 AND (account_id=$3 OR account_id IS NULL)',proof['symbol'],proof['order_id'],self.account)
                cutover = account_cutover_ms(self.account)
                if cutover is not None:
                    epoch = order_epoch(proof.get('executed_at'), cutover)
                    source = [r for r in source if order_epoch(r['executed_at'],cutover) == epoch
                              and (epoch != 'classic' or r['account_id'] == self.account)]
                if ({str(row['id']) for row in source}!=set(proof['source_ids']) or {row['strategy'] for row in source}!={proof['strategy']} or {row['side'] for row in source}!={proof['response']['side']}):
                    raise EvidenceBlocked('authenticated_trade_record_source_changed')
            if proof.get('source_kind') == 'authenticated_pm_algo_link_and_durable_owner' and 'source_rows' in proof:
                actual = await self._pm_link_sources(connection.fetch, connection.fetchrow,
                                                     proof['symbol'], proof['response']['algoId'])
                if actual != proof['source_rows']:
                    raise EvidenceBlocked('authenticated_condition_source_changed')
            if proof.get('source_kind') == 'authenticated_classic_algo_link_and_durable_owner':
                response = proof['response']
                rows = await connection.fetch("SELECT id,strategy FROM trading.trade_records WHERE account_id=$1 AND symbol=$2 AND algo_id=$3 AND side=$4 AND order_type='CONDITIONAL_ORDER' AND executed_at>=timezone('Asia/Shanghai',to_timestamp($5::bigint/1000.0))",
                    self.account,proof['symbol'],str(response['algoId']),response['side'],account_cutover_ms(self.account))
                if ({str(r['id']) for r in rows} != set(proof['source_ids'])
                        or {r['strategy'] for r in rows} != {proof['strategy']}):
                    raise EvidenceBlocked('authenticated_condition_source_changed')
            if proof.get('source_kind')=='authenticated_legacy_new_coin_entry':
                fields=('id','order_id','symbol','strategy','side','quantity')
                expected=[{key:item['row'][key] for key in fields} for item in proof['source_rows'] if item['table']=='new_coin.orders']
                actual=[dict(row) for row in await connection.fetch('SELECT id,order_id,symbol,strategy,side,quantity FROM new_coin.orders WHERE symbol=$1 AND order_id=$2',proof['symbol'],proof['order_id'])]
                if canonical(sorted(expected,key=lambda row:row['id']))[1]!=canonical(sorted(actual,key=lambda row:row['id']))[1] or not expected:
                    raise EvidenceBlocked('authenticated_legacy_entry_source_changed')
            if proof.get('source_kind')!='authenticated_retained_pm_condition_owner':
                continue
            fields=('id','strategy_name','account_id','symbol','algo_id')
            expected=[{key:item['row'][key] for key in fields} for item in proof['source_rows'] if item['table']=='btc_eth.condition_orders']
            actual=[dict(row) for row in await connection.fetch('SELECT id,strategy_name,account_id,symbol,algo_id FROM btc_eth.condition_orders WHERE symbol=$1 AND algo_id=$2 AND (account_id=$3 OR account_id IS NULL) AND ($4::bigint IS NULL OR created_at IS NULL OR created_at < to_timestamp($4::double precision/1000)::timestamp)',proof['symbol'],int(proof['response']['algoId']),self.account,account_cutover_ms(self.account))]
            if sorted(expected,key=lambda row:row['id'])!=sorted(actual,key=lambda row:row['id']) or not expected:
                raise EvidenceBlocked('authenticated_condition_source_changed')
        report = await read_monthly_economic_report(_SnapshotDB(connection,snapshot.get('authenticated_order_owners',())), self.account, snapshot.get('income_start_ms',start_ms), end_ms + 1,
                                                   include_reviewed_overrides=False,
                                                   proven_tail_start_ms=snapshot.get('collection_start_ms'))
        fills=await self._fill_rows(connection.fetch,start_ms,end_ms,snapshot)
        pm_rows = {}
        for fill in fills:
            key = order_key(self.account, fill)
            if key[2] == 'pm':
                pm_rows.setdefault(key[:2], []).append(fill)
        for proof in snapshot.get('authenticated_order_owners', ()):
            if proof.get('pm_fill_sha256'):
                rows = pm_rows.get((proof['symbol'], str(proof['order_id'])), ())
                if canonical(sorted(self._fill_signatures(rows)))[1] != proof['pm_fill_sha256']:
                    raise EvidenceBlocked('archived_pm_owner_fill_changed')
        for interval in snapshot.get('extended_fill_coverage', ()):
            if interval.get('pm_prefix_sha256'):
                left = datetime.fromtimestamp(interval['start_ms']/1000, timezone.utc)
                rows = [r for r in fills if r['symbol'] == interval['symbol'] and left <= r['trade_time_utc'] < start]
                if canonical(sorted(self._fill_signatures(rows)))[1] != interval['pm_prefix_sha256']:
                    raise EvidenceBlocked('archived_pm_opening_fills_changed')
        orders = [dict(row) for row in await connection.fetch('''SELECT account_id,symbol,order_id,strategy,side,status,order_type,
            realized_pnl,executed_at FROM trading.trade_records WHERE account_id=$1 AND order_id IS NOT NULL''', self.account)]
        orders.extend(snapshot.get('authenticated_order_owners',()))
        if account_cutover_ms(self.account) is not None:
            for fill in fills:
                fill['order_epoch'] = order_key(self.account, fill)[2]
            for order in orders:
                order['order_epoch'] = order_key(self.account, order, clock='executed_at')[2]
        for order in orders:
            at=order.get('executed_at')
            if isinstance(at,datetime) and at.tzinfo is None:
                order['executed_at']=at.replace(tzinfo=SHANGHAI)
        pending = [dict(row) for row in await connection.fetch("SELECT * FROM trading.entry_risk_reservation WHERE account_id=$1 AND strategy_id='hrs' AND state<>'released'", self.account)]
        return report, fills, orders, pending

    def _entries_clear(self, snapshot, orders, pending, *, bootstrap,fills=()):
        owners = order_owners(self.account, orders)
        live_epoch = 'classic' if self.api.use_unified_account is False else 'pm'
        for row in snapshot['open_orders']:
            if not isinstance(row, dict) or not row.get('symbol'):
                raise EvidenceBlocked('open_order_identity_missing')
            if row.get('reduceOnly') is True or str(row.get('reduceOnly')).lower() == 'true':
                continue
            cutover = account_cutover_ms(self.account)
            if cutover is not None and (row.get('time') is None or (int(row['time']) >= cutover) != (live_epoch == 'classic')):
                raise EvidenceBlocked('outstanding_entry_epoch_unproven')
            choices = owners.get((row['symbol'], str(row.get('orderId')), live_epoch), set())
            if len(choices) != 1 or None in choices:
                raise EvidenceBlocked('outstanding_entry_owner_unproven')
            if 'hrs' in choices:
                raise EvidenceBlocked('outstanding_hrs_entry')
        for row in pending:
            proof=snapshot.get('settled_reservations',{}).get(row['client_order_id'])
            cutover = account_cutover_ms(self.account)
            if cutover is not None and (order_epoch(row.get('created_at'),cutover) != live_epoch or not proof
                    or proof.get('time') is None or (int(proof['time']) >= cutover) != (live_epoch == 'classic')):
                raise EvidenceBlocked('settled_reservation_epoch_unproven')
            if proof is None:
                raise EvidenceBlocked('outstanding_hrs_reservation')
            key = (row['symbol'], str(proof['orderId']), live_epoch)
            exact = [fill for fill in fills if order_key(self.account,fill) == key]
            if (not exact or sum((number(fill['qty'],'settled_fill_quantity') for fill in exact),Decimal(0))!=number(proof['executedQty'],'settled_entry_quantity')
                    or owners.get(key)!={'hrs'}):
                raise EvidenceBlocked('settled_reservation_fill_proof_missing')

    async def _allocation_audit(self, connection, bootstrap, as_of, *, history_policy=None):
        control=await connection.fetchrow('SELECT version,installed_at FROM trading.hrs_allocation_audit_control WHERE singleton')
        triggers=await connection.fetchval("""SELECT count(*) FROM pg_trigger
            WHERE tgrelid='public.capital_allocation'::regclass AND tgenabled='O'
            AND ((tgname='hrs_allocation_serialize' AND tgfoid='trading.hrs_serialize_allocation_change()'::regprocedure)
              OR (tgname='hrs_allocation_capture' AND tgfoid='trading.hrs_capture_allocation_event()'::regprocedure)
              OR (tgname='hrs_allocation_no_truncate' AND tgfoid='trading.hrs_reject_allocation_history_change()'::regprocedure))""")
        if not control or control['version']!=1 or triggers!=3 or control['installed_at']>as_of:
            raise EvidenceBlocked('allocation_event_history_missing')
        raw=await connection.fetchval("SELECT COALESCE(jsonb_agg(to_jsonb(a) ORDER BY id),'[]'::jsonb) FROM public.capital_allocation a")
        def decode(value):
            return json.loads(value,parse_float=Decimal) if isinstance(value,str) else value
        current_rows=decode(raw)
        last=await connection.fetchrow('SELECT COALESCE(max(event_id),0) AS id,max(statement_at) AS latest FROM trading.hrs_allocation_event')
        if last['latest'] is not None and last['latest']>as_of:
            raise EvidenceBlocked('allocation_event_after_observation')
        if bootstrap is None:
            # Validates selected identity too; a tied latest active row is not a
            # trustworthy baseline even if LIMIT 1 happened to choose one.
            allocation_event_changes(current_rows,(),current_rows,as_of,as_of)
            return dict(version=1,event_id=last['id'],baseline=current_rows,baseline_json=raw,journal=[],changes=())
        if (bootstrap['allocation_audit_version']!=1 or bootstrap['allocation_audit_event_id'] is None
                or bootstrap['allocation_audit_baseline'] is None or control['installed_at']>bootstrap['inception']):
            raise EvidenceBlocked('allocation_event_history_missing')
        baseline=decode(bootstrap['allocation_audit_baseline'])
        journal=[]
        for row in await connection.fetch('SELECT * FROM trading.hrs_allocation_event WHERE event_id>$1 ORDER BY event_id',bootstrap['allocation_audit_event_id']):
            event=dict(row)
            event['old_row']=decode(event['old_row'])
            event['new_row']=decode(event['new_row'])
            journal.append(event)
        selector = (AcceptedAllocationSelector(history_policy, baseline, journal)
                    if history_policy is not None and history_policy.automatic_allocation else None)
        changes=allocation_event_changes(baseline,journal,current_rows,bootstrap['inception'],as_of,
            select_allocation=selector)
        economic = selector(current_rows, as_of) if selector is not None else None
        if selector is not None:
            await selector.verify(connection, self.account)
        month = as_of.astimezone(SHANGHAI).strftime('%Y-%m')
        carried = bool(economic is not None and economic.source['month'][:7] != month)
        return dict(version=1,event_id=last['id'],baseline=baseline,journal=journal,changes=changes,
            economic_allocation=economic, allocation_carried=carried)

    def _allocation_flows(self,state,changes,events,fills,orders,as_of):
        existing={flow.event_id:flow for flow in state.cash_flows}
        owners=order_owners(self.account,orders)
        flows=[]
        valuation_state=state
        for change in changes:
            identity='allocation:'+change.event_id
            if identity in existing:
                if existing[identity].amount!=change.delta or existing[identity].occurred_at!=change.occurred_at:
                    raise EvidenceBlocked('allocation_event_history_conflict')
                continue
            if change.occurred_at<=valuation_state.as_of:
                raise EvidenceBlocked('late_allocation_requires_reconciliation')
            # Trigger time is a lower bound on commit visibility, not an invented
            # commit timestamp. NAV must be invariant across the uncertainty
            # interval before we can unitize this event without guessing.
            if change.transaction_id is not None:
                economic_change=any(change.not_before<=event.occurred_at<=as_of for event in events)
                exposure_change=any(change.not_before<=row['trade_time_utc']<=as_of
                    and 'hrs' in owners.get(order_key(self.account,row),set()) for row in fills)
                if economic_change or exposure_change:
                    raise EvidenceBlocked('allocation_effective_nav_unproven')
            try:
                before=flat_boundary_observation(valuation_state,change.occurred_at,self._now(),fills,orders,events,coverage_complete=True,opening_inventory=self._anchor_inventory)
            except EvidenceBlocked:
                raise EvidenceBlocked('allocation_nav_nonflat_unproven') from None
            before_state=reconcile_ledger(valuation_state,before)
            flow=CashFlow(identity,change.delta,change.occurred_at,state.segment_id,
                          before_state.nav,change.evidence_sha256)
            applied=LedgerObservation(before.as_of,state.segment_id,before.incomes,(flow,),(),before.as_of,before.as_of,True,True)
            valuation_state=reconcile_ledger(valuation_state,applied)
            flows.append(flow)
        return tuple(flows)

    def _opening_marks(self,anchor):
        marks=[]
        for raw in anchor.get('opening_hrs_marks',()):
            if raw.get('verified') is not True:
                raise EvidenceBlocked('opening_mark_proof_missing')
            at=raw['marked_at']
            marks.append(PositionMark(raw['position_id'],raw['segment_id'],number(raw['quantity'],'opening_quantity'),
                number(raw['entry_price'],'opening_entry'),number(raw['mark_price'],'opening_mark'),
                datetime.fromisoformat(at) if isinstance(at,str) else at,True))
        return tuple(marks)

    async def _policy_revision(self, connection):
        row = await connection.fetchrow('''SELECT p.revision FROM trading.strategy_risk_policy p
            JOIN trading.strategy_risk_active a USING(account_id,strategy_id,revision)
            WHERE p.account_id=$1 AND p.strategy_id='hrs' AND p.effective_at <= $2 AND p.expires_at > $2''', self.account, self._now())
        if row is None:
            raise EvidenceBlocked('missing_active_equity_policy')
        return row['revision']

    async def _projection(self, connection, revision, result, evidence, *, budget_sources=None):
        from .temporary_gap_waiver import apply_temporary_gap_waiver
        result, waiver_expiry = await apply_temporary_gap_waiver(
            connection, self.account, result, evidence, now=self._now())
        if budget_sources is not None:
            try:
                evidence['drawdown_budget'] = _drawdown_budget_evidence(*budget_sources, evidence)
            except (ValueError, TypeError, ArithmeticError, KeyError, AttributeError):
                evidence['drawdown_budget_unavailable']='drawdown_budget_source_invalid'
                if result.get('allowed'):
                    result = dict(result, allowed=False, reasons=[*result['reasons'], 'drawdown_budget_source_invalid'])
                    evidence['result'] = result
        elif result.get('allowed'):
            result = dict(result, allowed=False, reasons=[*result['reasons'], 'drawdown_budget_source_missing'])
            evidence['result'] = result
        saved=evidence
        publication=evidence.get('capture',{}).get('funding_publication',{})
        if 'forecasts_ref' in publication:
            # Recheck the exact source prefix on the existing locked lease.
            # Runtime deadlines must use this same verified set, never an empty
            # default introduced by changing the persisted representation.
            verified=_runtime_forecasts(await load_forecasts_ref(connection,publication['forecasts_ref'],account_id=self.account))
            if canonical(verified)[1]!=canonical(publication.get('forecasts'))[1]:
                raise EvidenceBlocked('funding_forecasts_ref_runtime_mismatch')
            saved=dict(evidence,capture=dict(evidence['capture'],funding_publication={key:value for key,value in publication.items() if key!='forecasts'}))
        encoded, digest = canonical(saved)
        as_of, available = evidence['as_of'], evidence['available_at']
        if storage_mode() == 'write':
            await write_equity(connection, self.account, digest, evidence.get('segment_id'),
                               as_of, available, encoded, canonical)
        else:
            await connection.execute('''INSERT INTO trading.hrs_equity_evidence
                (account_id,evidence_sha256,segment_id,as_of,available_at,payload) VALUES($1,$2,$3,$4,$5,$6::jsonb)
                ON CONFLICT(account_id,evidence_sha256) DO NOTHING''', self.account, digest,
                evidence.get('segment_id'), as_of, available, encoded)
        expiry = as_of + timedelta(seconds=120) if result['ready'] else as_of
        if waiver_expiry is not None:
            expiry = min(expiry, waiver_expiry)
        if result['ready']:
            # 日内原点在北京时间零点变化，旧凭证不能跨日继续支出预算。
            midnight=as_of.astimezone(SHANGHAI).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
            expiry=min(expiry,midnight)
            if result.get('history_status') == 'ACCEPTED_GAPS':
                month = as_of.astimezone(SHANGHAI).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
                next_month = (month + timedelta(days=32)).replace(day=1)
                expiry = min(expiry, next_month)
            capture=evidence.get('capture',{})
            held=set(capture.get('local',{}))
            for forecast in capture.get('funding_publication',{}).get('forecasts',()):
                due=forecast['next_funding_time']
                if (forecast['symbol'] in held and forecast['source_time']<=forecast['received_at']<=as_of<due):
                    expiry=min(expiry,due)
        await connection.execute('''INSERT INTO trading.strategy_equity_gate
            (account_id,strategy_id,policy_revision,ready,allowed,as_of,valid_until,reasons,evidence_sha256)
            VALUES($1,'hrs',$2,$3,$4,$5,$6,$7::jsonb,$8)
            ON CONFLICT(account_id,strategy_id) DO UPDATE SET policy_revision=EXCLUDED.policy_revision,
            ready=EXCLUDED.ready,allowed=EXCLUDED.allowed,as_of=EXCLUDED.as_of,valid_until=EXCLUDED.valid_until,
            reasons=EXCLUDED.reasons,evidence_sha256=EXCLUDED.evidence_sha256,updated_at=clock_timestamp()''',
            self.account, revision, result['ready'], result['allowed'], as_of, expiry,
            json.dumps(result['reasons']), digest)
        return dict(result, as_of=as_of, valid_until=expiry, policy_revision=revision, evidence_sha256=digest)

    def _history_start(self,inception,as_of):
        return max(inception,as_of-timedelta(days=30))

    def _history_complete(self, checkpoints, fills, orders, inception, *, since=None):
        if not checkpoints:
            return False
        required=max(self._history_start(inception,checkpoints[-1].as_of),since or inception)
        if checkpoints[0].as_of > required:
            return False
        owners=order_owners(self.account, orders)
        for left, right in zip(checkpoints, checkpoints[1:]):
            if right.as_of<=required:
                continue
            left_at=max(left.as_of,required)
            if right.as_of - left_at <= timedelta(seconds=120):
                continue
            positions = owned_fill_positions(self.account, fills, orders, through=left_at, after=inception,opening_inventory=self._anchor_inventory)
            if any(owner == 'hrs' and qty != 0 for (owner, _), (qty, _) in positions.items()):
                return False
            if any(left_at < row['trade_time_utc'] <= right.as_of
                   and 'hrs' in owners.get(order_key(self.account,row), set()) for row in fills):
                return False
        return True

    def _gate_history(self, samples, fills, orders, inception):
        as_of = samples[-1].as_of
        midnight = datetime.combine(as_of.astimezone(SHANGHAI).date(), time.min, SHANGHAI)
        return GateHistory(tuple(samples), self._history_start(inception,as_of), as_of,
                           self._history_complete(samples,fills,orders,inception),
                           self._history_complete(samples,fills,orders,inception,since=midnight))

    async def _reviewed_history(self, connection, stored, state, checkpoints, samples, fills, orders, evidence):
        manifest_path = Path(__file__).with_name('equity_history_gap_review.json')
        if not manifest_path.is_file():
            return None
        plan = json.loads(manifest_path.read_text())
        if (plan['account'] != self.account or plan['segment'] != state.segment_id
                or not self.allow_inception or state.as_of - state.inception >= timedelta(days=30)):
            return None
        repair_id = canonical(plan)[1]
        if await connection.fetchval("""SELECT EXISTS (SELECT 1 FROM trading.hrs_equity_reconciliation
            WHERE account_id=$1 AND segment_id=$2 AND receipt->>'repair_id'=$3)""",
            self.account,state.segment_id,repair_id):
            return None
        raw = await connection.fetchval(f"""SELECT {equity_payload_sql()} FROM trading.hrs_equity_evidence
            WHERE account_id=$1 AND segment_id=$2 AND evidence_sha256=$3""",
            self.account,state.segment_id,plan['archive_sha256'])
        if raw is None:
            raise EvidenceBlocked('history_gap_archive_missing')
        archive = json.loads(raw) if isinstance(raw,str) else raw
        collection = archive['source_collection']
        if (canonical(archive)[1] != plan['archive_sha256'] or collection.get('complete') is not True
                or collection.get('gaps') or not archive['result'].get('ledger_version')):
            raise EvidenceBlocked('history_gap_archive_invalid')
        now = self._now()
        added, bars = reconstruct_gaps(plan,self.account,state,checkpoints,fills,orders,self._anchor_inventory,now)
        full_series = tuple(sorted((*samples,*added),key=lambda item:item.as_of))
        history = self._gate_history(full_series,fills,orders,state.inception)
        if not history.complete:
            raise EvidenceBlocked('history_gap_remaining_exposure_unproven')
        prior = replay_inception_latches(stored.gate,full_series)
        prior=await self._saved_gap_latches(connection,prior,state,full_series,evidence)
        gate = evaluate_loss_gate(prior,state.checkpoint,history,allow_inception_segment=self.allow_inception)
        evidence['capture']['historical_mark_bars'].update(bars)
        receipt = dict(kind='reviewed_historical_mark_gap_v1', repair_id=repair_id, available_at=now,
                       as_of=state.as_of, source_evidence_sha256=plan['archive_sha256'],
                       gap_endpoints=[{key:item[key] for key in ('left','right')} for item in plan['gaps']],
                       backfilled_points=len(added), retained_mark_bars=len(bars),
                       valued_series_sha256=canonical([asdict(point) for point in added])[1])
        return RebuiltHistory(state,gate,full_series,receipt)

    async def _saved_gap_latches(self,connection,prior,state,samples,evidence,extra=()):
        rows=await connection.fetch("""SELECT receipt_sha256,available_at,receipt FROM trading.hrs_equity_reconciliation
            WHERE account_id=$1 AND segment_id=$2 AND receipt->>'kind' IN ('automatic_constant_mark_gap_v1','automatic_event_mark_gap_v2','accepted_live_mark_gap_v1')
            ORDER BY after_state_version LIMIT 4097""",self.account,state.segment_id)
        if len(rows)>4096:raise EvidenceBlocked('history_gap_automatic_receipt_budget')
        bounds=[];refs=[];endpoints={}
        replay=None
        for row in rows:
            receipt=json.loads(row['receipt']) if isinstance(row['receipt'],str) else row['receipt']
            if canonical(receipt)[1]!=row['receipt_sha256'] or row['available_at']>self._now():
                raise EvidenceBlocked('history_gap_automatic_receipt_invalid')
            if not gap_receipt_active(receipt,max(state.inception,state.as_of-timedelta(days=30)),state.as_of):continue
            if replay is None:
                replay=OwnedFillReplay(self.account,evidence['fills'],evidence['order_owners'],
                    after=state.inception,opening_inventory=self._anchor_inventory)
            active=[bound for bound in revalue_gap_bounds(receipt,state,samples,evidence['fills'],evidence['order_owners'],self._anchor_inventory,replay=replay)
                if datetime.fromisoformat(bound['as_of'])>=max(state.inception,state.as_of-timedelta(days=30))]
            for gap in receipt['mark_gaps']:
                for key in ('left','right'):
                    at=datetime.fromisoformat(gap[key]);endpoints[at]=next(point for point in samples if point.as_of==at)
            if receipt.get('account_id')!=self.account or receipt.get('segment_id')!=state.segment_id:
                raise EvidenceBlocked('history_gap_automatic_receipt_identity')
            verify_mark_receipts(dict(profile=receipt.get('kind'),available_at=receipt['available_at'],gaps=receipt['mark_gaps'],http_receipts=receipt['http_receipts']),self._now())
            refs.append(dict(receipt_sha256=row['receipt_sha256'],available_at=row['available_at'],receipt=receipt))
            bounds.extend(dict(bound,receipt_sha256=row['receipt_sha256'],source_available_at=row['available_at']) for bound in active)
            if len(bounds)>65536:raise EvidenceBlocked('history_gap_automatic_bound_budget')
        if refs:
            valuation=dict(ledger_state=ledger_to_dict(state),checkpoint_endpoints=[asdict(endpoints[key]) for key in sorted(endpoints)],
                opening_inventory=copy.deepcopy(self._anchor_inventory))
            valuation_sha=canonical(valuation)[1];valuation_available=self._now()
            bounds=[dict(bound,valuation_sha256=valuation_sha,valuation_available_at=valuation_available) for bound in bounds]
            evidence['history_gap_bounds']=dict(version='hrs_conservative_gap_bounds_v1',account_id=self.account,
                segment_id=state.segment_id,available_at=valuation_available,receipts=refs,bounds=bounds,
                valuation=valuation,valuation_sha256=valuation_sha,valuation_available_at=valuation_available)
        return apply_conservative_bounds(prior,state,samples,[*bounds,*extra]) if bounds or extra else prior

    async def _automatic_history(self,connection,stored,state,checkpoints,samples,fills,orders,evidence):
        plan=evidence['capture'].get('automatic_history_gap',{})
        if plan.get('status')!='complete':return None
        if plan.get('profile')!=EVENT_GAP_KIND:
            raise EvidenceBlocked('history_gap_automatic_profile')
        if plan.get('parent_ledger_version')!=stored.version:
            raise EvidenceBlocked('history_gap_automatic_parent_changed')
        parent=await connection.fetchrow(f'SELECT {equity_payload_sql()} FROM trading.hrs_equity_evidence WHERE account_id=$1 AND evidence_sha256=$2',self.account,plan['parent_evidence_sha256'])
        payload=json.loads(parent['payload']) if parent is not None and isinstance(parent['payload'],str) else (parent['payload'] if parent else None)
        if payload is None or canonical(payload)[1]!=plan['parent_evidence_sha256']:
            raise EvidenceBlocked('history_gap_automatic_parent_invalid')
        if (payload.get('account_id')!=self.account or payload.get('segment_id')!=state.segment_id
                or payload.get('result',{}).get('ledger_version')!=stored.version
                or datetime.fromisoformat(payload['as_of'])!=stored.ledger.as_of
                or payload.get('source_collection',{}).get('complete') is not True
                or payload.get('source_collection',{}).get('gaps')
                or payload.get('income_report',{}).get('id_match_and_coverage_complete') is not True):
            raise EvidenceBlocked('history_gap_automatic_parent_invalid')
        verify_mark_receipts(plan,self._now())
        expected=plan_event_gaps(self.account,state,checkpoints,fills,orders,self._anchor_inventory)
        actual=[dict(left=item['left'],right=item['right'],symbols=sorted(item['bars'])) for item in plan['gaps']]
        if actual!=expected:raise EvidenceBlocked('history_gap_automatic_path_changed')
        added,bars=reconstruct_gaps(plan,self.account,state,checkpoints,fills,orders,self._anchor_inventory,self._now())
        full=tuple(sorted((*samples,*added),key=lambda point:point.as_of))
        bounds=gap_nav_envelopes(plan,state,full,fills,orders,self._anchor_inventory)
        bounds=[dict(bound,source_units=str(max((point for point in checkpoints if point.as_of<=datetime.fromisoformat(bound['as_of'])),key=lambda point:point.as_of).units)) for bound in bounds]
        prior=replay_inception_latches(stored.gate,full)
        prior=await self._saved_gap_latches(connection,prior,state,full,evidence,bounds)
        history=self._gate_history(full,fills,orders,state.inception)
        gate=evaluate_loss_gate(prior,state.checkpoint,history,allow_inception_segment=self.allow_inception)
        receipt=dict(kind=EVENT_GAP_KIND,available_at=self._now(),as_of=state.as_of,
            after_ledger_sha256=canonical(ledger_to_dict(state))[1],after_gate_sha256=canonical(gate.state.to_dict())[1],
            source_evidence_sha256=plan['parent_evidence_sha256'],source_ledger_version=stored.version,account_id=self.account,segment_id=state.segment_id,mark_gaps=plan['gaps'],
            gap_endpoints=[{key:item[key] for key in ('left','right')} for item in plan['gaps']],
            http_receipts=plan['http_receipts'],conservative_bounds=bounds,history_complete=history.complete,
            backfilled_points=len(added),retained_mark_bars=len(bars),valued_series_sha256=canonical([asdict(point) for point in added])[1])
        evidence['capture']['historical_mark_bars'].update(bars)
        return RebuiltHistory(state,gate,full,receipt)

    async def _commit_accepted_history(self, connection, bootstrap, snapshot, collection,
                                       start_ms, end_ms, policy):
        """Continue the existing ledger with an accepted prefix and strict live path."""
        as_of = snapshot['captured_at']
        if bootstrap is None or not timedelta(0) <= self._now()-as_of < timedelta(seconds=120):
            raise EvidenceBlocked('accepted_history_existing_fresh_segment_required')
        actual_policy = await read_history_acceptance(connection, self.account, now=self._now(),
                                                       expected_uid=self._history_uid_cache[1])
        if actual_policy is None or actual_policy.receipt_sha256 != policy.receipt_sha256:
            raise EvidenceBlocked('history_acceptance_changed_during_capture')
        if as_of < policy.accepted_through:
            raise EvidenceBlocked('history_acceptance_after_observation')
        actual = await connection.fetchrow('SELECT * FROM trading.hrs_equity_segment WHERE account_id=$1 FOR UPDATE', self.account)
        if actual is None or actual['segment_id'] != bootstrap['segment_id']:
            raise EvidenceBlocked('bootstrap_changed_retry_collection')
        segment = actual['segment_id']
        session = LossGateSession(connection, self.account, segment)
        stored = await session.load()
        await verify_resume_sampling_amendment(connection, policy, stored)
        state = stored.ledger
        if as_of <= state.as_of:
            raise EvidenceBlocked('observation_not_advanced')
        original_report, fills, orders, pending = await self._read_source(connection,start_ms,end_ms,snapshot)
        flat = policy.classic_flat_at
        if any(row['trade_time_utc'] == flat for row in fills):
            raise EvidenceBlocked('classic_flat_anchor_fill_collision')
        fills = [row for row in fills if flat < row['trade_time_utc'] <= as_of]
        reader = _SnapshotDB(connection,snapshot.get('authenticated_order_owners',()))
        current_report = await read_monthly_economic_report(reader,self.account,int(flat.timestamp()*1000),end_ms+1,
            include_reviewed_overrides=False,include_derived_attribution=True,
            proven_tail_start_ms=snapshot.get('collection_start_ms'))
        complete = (current_report.get('account_coverage_complete') is True
                    and not current_report.get('coverage_gaps') and not current_report.get('missing_income_fills'))
        physical={row['symbol']:number(row['positionAmt'],'owner_path_inventory') for row in snapshot['inventory'] if number(row['positionAmt'],'owner_path_inventory')!=0}
        path_proofs=certify_owned_inventory_paths(self.account,physical,fills,orders,coverage_complete=complete)
        self._anchor_inventory=()
        self._entries_clear(snapshot,orders,pending,bootstrap=False,fills=fills)
        marks=prove_positions(self.account,segment,as_of,snapshot['inventory'],snapshot['independent'],snapshot['local'],
            fills,orders,snapshot['marks'],bootstrap=False,inception=flat,opening_inventory=())
        current=owned_fill_positions(self.account,fills,orders,through=as_of,after=flat)
        inventory=tuple(dict(strategy=owner,symbol=symbol,quantity=str(qty),entry_price=str(basis))
            for (owner,symbol),(qty,basis) in current.items() if qty!=0)
        current_report=attribute_funding_from_inventory(current_report,self.account,as_of,fills,orders,inventory,
            coverage_complete=complete,available_at=self._now())
        publication=snapshot.get('funding_publication',{})
        funding_proofs=require_funding_publication(self.account,flat,as_of,fills,orders,inventory,
            publication.get('forecasts',()),publication.get('published_rates',{}),current_report,
            live_start=policy.accepted_through,published_coverage=publication.get('published_coverage'),
            funding_info=publication.get('funding_info'),available_at=self._now())
        current_events=attributed_incomes(current_report,self.account,segment)
        historical_report=await read_monthly_economic_report(reader,self.account,
            int(policy.accepted_from.timestamp()*1000),int(flat.timestamp()*1000),
            include_reviewed_overrides=True,include_derived_attribution=True)
        historical=observed_historical_incomes(historical_report,self.account,segment,policy)
        anchor=json.loads(actual['opening_evidence']) if isinstance(actual['opening_evidence'],str) else actual['opening_evidence']
        prior_revision=await connection.fetchrow("SELECT receipt FROM trading.hrs_equity_reconciliation WHERE account_id=$1 AND segment_id=$2 AND receipt ? 'opening_anchor_revision' ORDER BY after_state_version DESC LIMIT 1",self.account,segment)
        if prior_revision:
            revised=json.loads(prior_revision['receipt']) if isinstance(prior_revision['receipt'],str) else prior_revision['receipt']
            credits=list(revised['opening_anchor_revision']['new_credits'].values())
        else:
            credits=anchor.get('credited_opening_income',())
        events=retained_income_events(state,historical,current_events,opening_credits=credits)
        audit=await self._allocation_audit(connection,actual,as_of,history_policy=policy)
        flows=self._allocation_flows(state,audit['changes'],events,fills,orders,as_of)
        # Existing unitized flows stay intact; any newly accepted funding must
        # still have the ordinary journal and event-time NAV proof.
        expected_allocation=number(anchor['allocation']['allocated_amount'],'opening_allocation')+sum((change.delta for change in audit['changes']),Decimal(0))
        actual_allocation=audit.get('economic_allocation') or allocation_evidence(await connection.fetchrow('''SELECT id,month,entries,created_at FROM public.capital_allocation
            WHERE left(month::text,7)=$1 AND status='active' ORDER BY created_at DESC LIMIT 1''',as_of.astimezone(SHANGHAI).strftime('%Y-%m')),as_of)
        if expected_allocation != actual_allocation.amount:
            raise EvidenceBlocked('allocation_event_history_amount_mismatch')
        checkpoints=list(await effective_checkpoints(connection,self.account,segment))
        evidence=dict(account_id=self.account,segment_id=segment,as_of=as_of,available_at=self._now(),
            capture=snapshot,source_collection=collection,income_report=original_report,
            historical_income_report=historical_report,current_income_report=current_report,
            history_status='ACCEPTED_GAPS',history_acceptance_sha256=policy.receipt_sha256,
            history_acceptance_revision=policy.revision,accepted_through=policy.accepted_through,
            current_path_from=flat,inventory_owner_path_proofs=path_proofs,
            funding_publication_proofs=funding_proofs,fills=fills,order_owners=orders,
            allocation_audit=dict(version=audit['version'],through_event_id=audit['event_id'],journal=audit['journal'],
                economic_allocation=actual_allocation.source, allocation_carried=audit['allocation_carried']),
            reconstructed_boundaries=[])
        obs=LedgerObservation(as_of,segment,events,flows,marks,as_of,snapshot['captured_at'],False,True,
            accepted_history=accepted_history(policy,as_of,current_complete_from=flat))
        candidate=reconcile_ledger(state,obs)
        needs_live_repair=not self._history_complete(checkpoints+[candidate.checkpoint],fills,orders,flat,
            since=policy.accepted_through)
        # 缺口恢复必须绑定原父版本；闭合分钟序列本身提供午夜点，不能先提交午夜而使父版本失效。
        midnight=datetime.combine(state.as_of.astimezone(SHANGHAI).date()+timedelta(days=1),time.min,SHANGHAI)
        while midnight < as_of and not needs_live_repair:
            if midnight < flat:
                # No exact historical day origin is invented for accepted PM gaps.
                midnight += timedelta(days=1)
                continue
            boundary=historical_boundary_observation(state,midnight,self._now(),fills,orders,events,
                coverage_complete=complete,opening_inventory=(),historical_bars=snapshot.get('historical_mark_bars'),account=self.account)
            boundary=replace(boundary,cash_flows=tuple(flow for flow in flows if flow.occurred_at<=midnight),
                income_complete=False,accepted_history=accepted_history(policy,midnight,current_complete_from=flat))
            state=reconcile_ledger(state,boundary)
            samples=checkpoints+[state.checkpoint]
            daily=self._history_complete(samples,fills,orders,flat,since=midnight)
            live=self._history_complete(samples,fills,orders,flat,since=min(policy.accepted_through,midnight))
            gate=observed_gate(stored.gate,state.checkpoint,samples,policy=policy,
                current_complete=live,daily_complete=daily,complete_from=state.inception)
            stored=await session.commit(state,gate.state,expected_version=stored.version,
                checkpoint_id=f'{segment}:{int(midnight.timestamp()*1000)}')
            checkpoints.append(state.checkpoint)
            evidence['reconstructed_boundaries'].append(dict(effective_at=midnight,available_at=self._now(),
                source='verified_classic_inventory_and_observed_income',historical_income_complete=False))
            midnight += timedelta(days=1)
        state=candidate if needs_live_repair else reconcile_ledger(state,obs)
        samples=checkpoints+[state.checkpoint]
        today=datetime.combine(as_of.astimezone(SHANGHAI).date(),time.min,SHANGHAI)
        daily=self._history_complete(samples,fills,orders,flat,since=today)
        live=self._history_complete(samples,fills,orders,flat,since=policy.accepted_through)
        if live:
            prior=await self._accepted_saved_gap_latches(connection,stored.gate,state,samples,evidence,anchor)
            gate=observed_gate(prior,state.checkpoint,samples,policy=policy,
                current_complete=True,daily_complete=daily,complete_from=state.inception)
            stored=await session.commit(state,gate.state,expected_version=stored.version,checkpoint_id=f'{segment}:{end_ms}')
        else:
            stored,gate,samples=await self._repair_accepted_live_gap(connection,stored,state,
                checkpoints,samples,fills,orders,evidence,anchor,policy,flat,today)
            await self._accepted_saved_gap_latches(connection,gate.state,stored.ledger,samples,evidence,anchor)
        result=dict(ready=gate.ready,allowed=gate.allow_new_risk,reasons=list(gate.reasons),
            window_label=gate.window_label,qualified_30_day=False,ledger_version=stored.version,
            history_status='ACCEPTED_GAPS',history_acceptance_revision=policy.revision,
            history_acceptance_sha256=policy.receipt_sha256,
            current_status='READY' if gate.allow_new_risk else ('EXCEEDED' if gate.ready else 'BLOCKED_CURRENT_DATA'),
            daily_return=str(gate.daily_return) if gate.daily_return is not None else None,
            observed_rolling_drawdown=str(gate.rolling_drawdown) if gate.rolling_drawdown is not None else None)
        if audit['allocation_carried']:
            result['allowed'] = False
            result['reasons'].append('allocation_month_missing')
            if gate.allow_new_risk:
                result['current_status'] = 'BLOCKED_ALLOCATION'
        evidence['result']=result
        evidence['available_at']=self._now()
        return await self._projection(connection,await self._policy_revision(connection),result,evidence,
            budget_sources=(stored.ledger,gate.state,samples))

    async def _repair_accepted_live_gap(self,connection,stored,state,checkpoints,
                                        samples,fills,orders,evidence,anchor,policy,flat,today):
        plan=evidence['capture'].get('accepted_live_gap',{})
        if (plan.get('status')!='complete' or plan.get('profile')!=ACCEPTED_LIVE_GAP_KIND
                or plan.get('parent_ledger_version')!=stored.version
                or plan.get('account')!=self.account or plan.get('segment')!=state.segment_id
                or len(plan.get('gaps',()))!=1):
            raise EvidenceBlocked('current_nav_history_incomplete')
        parent=await connection.fetchrow(f'''SELECT {equity_payload_sql()} FROM trading.hrs_equity_evidence
            WHERE account_id=$1 AND segment_id=$2 AND evidence_sha256=$3''',
            self.account,state.segment_id,plan['parent_evidence_sha256'])
        payload=json.loads(parent['payload']) if parent is not None and isinstance(parent['payload'],str) else (parent['payload'] if parent else None)
        if (payload is None or canonical(payload)[1]!=plan['parent_evidence_sha256']
                or payload.get('result',{}).get('ledger_version')!=stored.version
                or datetime.fromisoformat(payload['as_of'])!=stored.ledger.as_of
                or payload.get('source_collection',{}).get('complete') is not True
                or payload.get('source_collection',{}).get('gaps')
                or payload.get('current_income_report',{}).get('account_coverage_complete') is not True):
            raise EvidenceBlocked('accepted_live_gap_parent_changed')
        item=plan['gaps'][0]
        expected=plan_live_gap(self.account,state,checkpoints[-1],state.checkpoint,
                               fills,orders,self._anchor_inventory)
        if (item['left'],item['right'],item['symbols']) != (
                expected['left'],expected['right'],expected['symbols']):
            raise EvidenceBlocked('accepted_live_gap_path_changed')
        verify_mark_receipts(plan,self._now())
        added,retained=reconstruct_live_gap(self.account,state,item,fills,orders,self._anchor_inventory,
            checkpoints[-1].units,datetime.fromisoformat(plan['available_at']))
        full=tuple(sorted((*samples,*added),key=lambda point:point.as_of))
        live=self._history_complete(full,fills,orders,flat,since=policy.accepted_through)
        daily=self._history_complete(full,fills,orders,flat,since=today)
        if not live:
            raise EvidenceBlocked('current_nav_history_incomplete')
        bounds=live_gap_envelopes(self.account,state,item,fills,orders,self._anchor_inventory,
                                  checkpoints[-1].units)
        prior=await self._accepted_saved_gap_latches(connection,stored.gate,state,full,evidence,anchor)
        prior=apply_conservative_bounds(prior,state,full,bounds)
        gate=observed_gate(prior,state.checkpoint,full,policy=policy,
            current_complete=True,daily_complete=daily,complete_from=state.inception)
        evidence['capture']['historical_mark_bars'].update(retained)
        receipt=dict(kind=ACCEPTED_LIVE_GAP_KIND,account_id=self.account,segment_id=state.segment_id,
            as_of=state.as_of,available_at=self._now(),source_evidence_sha256=plan['parent_evidence_sha256'],
            source_income_report_sha256=canonical(evidence['current_income_report'])[1],
            after_ledger_sha256=canonical(ledger_to_dict(state))[1],
            after_gate_sha256=canonical(gate.state.to_dict())[1],
            mark_gaps=plan['gaps'],http_receipts=plan['http_receipts'],conservative_bounds=bounds,
            history_complete=live,backfilled_points=len(added),retained_mark_bars=len(retained),
            valued_series_sha256=canonical([asdict(point) for point in added])[1])
        rebuilt=RebuiltHistory(state,gate,full,receipt)
        return await activate_reconciliation(connection,self.account,stored,rebuilt),gate,full

    async def _accepted_saved_gap_latches(self, connection, prior, state, samples, evidence, anchor):
        """Retain old conservative marks with their original authenticated PM path."""
        exists=await connection.fetchval("""SELECT EXISTS(SELECT 1 FROM trading.hrs_equity_reconciliation
            WHERE account_id=$1 AND segment_id=$2 AND receipt->>'kind'
            IN ('automatic_constant_mark_gap_v1','automatic_event_mark_gap_v2'))""",self.account,state.segment_id)
        if not exists:
            return await self._saved_gap_latches(connection,prior,state,samples,evidence)
        cutoff=datetime.fromtimestamp(account_cutover_ms(self.account)/1000,timezone.utc)
        archived=await connection.fetchrow(f"""SELECT evidence_sha256,{equity_payload_sql()} FROM trading.hrs_equity_evidence
            WHERE account_id=$1 AND segment_id=$2 AND as_of<$3 AND available_at<$3
            AND payload->'result' ? 'ledger_version' ORDER BY as_of DESC,available_at DESC LIMIT 1""",
            self.account,state.segment_id,cutoff)
        if archived is None:
            raise EvidenceBlocked('accepted_history_bound_source_missing')
        doc=json.loads(archived['payload']) if isinstance(archived['payload'],str) else archived['payload']
        if (canonical(doc)[1]!=archived['evidence_sha256'] or doc.get('account_id')!=self.account
                or doc.get('segment_id')!=state.segment_id
                or doc.get('source_collection',{}).get('complete') is not True
                or doc.get('source_collection',{}).get('gaps')):
            raise EvidenceBlocked('accepted_history_bound_source_invalid')
        historical=copy.deepcopy(doc['fills'])
        for fill in historical:
            if isinstance(fill['trade_time_utc'],str):
                fill['trade_time_utc']=datetime.fromisoformat(fill['trade_time_utc'])
        # Persist both sources with their original identity. No old fill is
        # projected into a classic order or fabricated into a missing PM cursor.
        complete_evidence=dict(evidence,fills=historical+evidence['fills'],
            order_owners=list(doc['order_owners'])+evidence['order_owners'])
        original=self._anchor_inventory
        self._anchor_inventory=tuple(anchor.get('opening_inventory',()))
        try:
            result=await self._saved_gap_latches(connection,prior,state,samples,complete_evidence)
        finally:
            self._anchor_inventory=original
        evidence['historical_bound_source_sha256']=archived['evidence_sha256']
        if 'history_gap_bounds' in complete_evidence:
            evidence['history_gap_bounds']=complete_evidence['history_gap_bounds']
        return result

    async def _commit(self, connection, bootstrap, snapshot, collection, start_ms, end_ms):
        as_of = snapshot['captured_at']
        if not timedelta(0) <= self._now()-as_of < timedelta(seconds=120):
            raise EvidenceBlocked('source_observation_stale')
        report, fills, orders, pending = await self._read_source(connection, start_ms, end_ms, snapshot)
        physical={row['symbol']:number(row['positionAmt'],'owner_path_inventory') for row in snapshot['inventory'] if number(row['positionAmt'],'owner_path_inventory')!=0}
        path_proofs=certify_owned_inventory_paths(self.account,physical,fills,orders,coverage_complete=not report.get('coverage_gaps') and not report.get('missing_income_fills') and report.get('account_coverage_complete') is True)
        allocation_row = await connection.fetchrow('''SELECT id,month,entries,created_at FROM public.capital_allocation
            WHERE left(month::text,7)=$1 AND status='active' ORDER BY created_at DESC LIMIT 1''', as_of.astimezone(SHANGHAI).strftime('%Y-%m'))
        allocation = allocation_evidence(dict(allocation_row) if allocation_row else None, as_of)
        revision = await self._policy_revision(connection)
        actual_bootstrap = await connection.fetchrow('SELECT * FROM trading.hrs_equity_segment WHERE account_id=$1 FOR UPDATE', self.account)
        if (bootstrap is None) != (actual_bootstrap is None) or (bootstrap and actual_bootstrap['segment_id'] != bootstrap['segment_id']):
            raise EvidenceBlocked('bootstrap_changed_retry_collection')
        effective_opening_cash=actual_bootstrap['opening_cash'] if actual_bootstrap else None
        opening_revision=None
        if actual_bootstrap:
            anchor=json.loads(actual_bootstrap['opening_evidence']) if isinstance(actual_bootstrap['opening_evidence'],str) else actual_bootstrap['opening_evidence']
            anchor_source_sha256=canonical(anchor)[1]
            if anchor.get('account_flat_anchor_certified') is not True and anchor.get('opening_inventory_certified') is not True:
                raise EvidenceBlocked('opening_inventory_anchor_unproven')
            prior=await connection.fetchrow("SELECT receipt FROM trading.hrs_equity_reconciliation WHERE account_id=$1 AND segment_id=$2 AND receipt ? 'opening_anchor_revision' ORDER BY after_state_version DESC LIMIT 1",self.account,actual_bootstrap['segment_id'])
            if prior:
                receipt=json.loads(prior['receipt']) if isinstance(prior['receipt'],str) else prior['receipt']
                corrected=receipt['opening_anchor_revision']
                anchor=dict(anchor,credited_opening_income=list(corrected['new_credits'].values()))
                effective_opening_cash=number(corrected['new_opening_cash'],'corrected_opening_cash',positive=True)
        audit=await self._allocation_audit(connection,actual_bootstrap,as_of)
        segment = actual_bootstrap['segment_id'] if actual_bootstrap else f'hrs-{uuid.uuid4().hex}'
        session = LossGateSession(connection, self.account, segment)
        stored = await session.load()
        self._entries_clear(snapshot, orders, pending, bootstrap=actual_bootstrap is None,fills=fills)
        if actual_bootstrap is None:
            symbols=[row['symbol'] for row in snapshot['inventory'] if number(row.get('positionAmt'),'position_quantity')!=0]
            claims=[dict(row) for row in await connection.fetch("SELECT id,symbol,strategy FROM trading.position_claims WHERE symbol=ANY($1::text[]) AND claim_state IN ('ACTIVE','PENDING') AND expires_at>clock_timestamp()",symbols)] if symbols else []
            marks,opening_inventory=certify_opening_inventory(self.account,segment,as_of,snapshot['inventory'],snapshot['independent'],
                snapshot['local'],fills,orders,snapshot['marks'],claims,covered_symbols=collection.get('position_symbols_covered',()))
            self._anchor_inventory=opening_inventory
            current_inventory=opening_inventory
        else:
            self._anchor_inventory=tuple(anchor.get('opening_inventory',()))
            marks=prove_positions(self.account,segment,as_of,snapshot['inventory'],snapshot['independent'],snapshot['local'],
                fills,orders,snapshot['marks'],bootstrap=False,inception=actual_bootstrap['inception'],opening_inventory=self._anchor_inventory)
            current=owned_fill_positions(self.account,fills,orders,through=as_of,after=actual_bootstrap['inception'],opening_inventory=self._anchor_inventory)
            current_inventory=tuple(dict(strategy=owner,symbol=symbol,quantity=str(qty),entry_price=str(basis)) for (owner,symbol),(qty,basis) in current.items() if qty!=0)
        report=attribute_funding_from_inventory(report,self.account,as_of,fills,orders,current_inventory,
            coverage_complete=not report.get('coverage_gaps') and not report.get('missing_income_fills') and report.get('account_coverage_complete') is True,available_at=self._now())
        publication=snapshot.get('funding_publication',{})
        funding_proofs=require_funding_publication(self.account,datetime.fromtimestamp(snapshot.get('income_start_ms',start_ms)/1000,timezone.utc),as_of,
            fills,orders,current_inventory,publication.get('forecasts',()),publication.get('published_rates',{}),report,
            live_start=actual_bootstrap['inception'] if actual_bootstrap else as_of,published_coverage=publication.get('published_coverage'),
            funding_info=publication.get('funding_info'),available_at=self._now())
        all_events=attributed_incomes(report,self.account,segment)
        if actual_bootstrap is None:
            period=datetime.combine(as_of.astimezone(SHANGHAI).date().replace(day=1),time.min,SHANGHAI)
            credited=tuple(event for event in all_events if event.occurred_at>=period)
            events=()
        else:
            old_credits={row['event_id']:row for row in anchor.get('credited_opening_income',())}
            credit_start=datetime.combine(actual_bootstrap['inception'].astimezone(SHANGHAI).date().replace(day=1),time.min,SHANGHAI)
            credited=tuple(event for event in all_events if credit_start<=event.occurred_at<=actual_bootstrap['inception'])
            actual_credits={event.event_id:dict(event_id=event.event_id,kind=event.kind,amount=str(event.amount),occurred_at=event.occurred_at.isoformat()) for event in credited}
            if actual_credits!=old_credits:
                if any(actual_credits.get(key)!=value for key,value in old_credits.items()):
                    raise EvidenceBlocked('opening_income_fact_conflict')
                corrected_cash=effective_opening_cash+sum((number(value['amount'],'opening_credit_amount') for key,value in actual_credits.items() if key not in old_credits),Decimal(0))
                opening_revision=dict(old_credits=old_credits,new_credits=actual_credits,old_opening_cash=str(effective_opening_cash),
                    new_opening_cash=str(corrected_cash),anchor_as_of=actual_bootstrap['inception'],available_at=self._now(),
                    source_report_sha256=canonical(report)[1],opening_evidence_sha256=anchor_source_sha256)
                effective_opening_cash=corrected_cash
            events=tuple(event for event in all_events if event.occurred_at>actual_bootstrap['inception'])
        evidence = dict(account_id=self.account, segment_id=segment, as_of=as_of, available_at=self._now(),
                        capture=snapshot, source_collection=collection, income_report=report,
                        fills=fills, order_owners=orders, inventory_owner_path_proofs=path_proofs,allocation=allocation.source,funding_publication_proofs=funding_proofs,
                        allocation_audit=dict(version=audit['version'],through_event_id=audit['event_id'],journal=audit['journal']),
                        reconstructed_boundaries=[])
        if actual_bootstrap is None:
            if stored is not None:
                raise EvidenceBlocked('bootstrap_existing_economics_unreconciled')
            # A fill anywhere in the inventory capture interval defeats a flat
            # point proof even if it roundtripped back to zero before the response.
            if any(snapshot['started_at']<=row['trade_time_utc']<=as_of for row in fills):
                raise EvidenceBlocked('bootstrap_capture_contains_account_fills')
            evidence['account_flat_anchor_certified']=not opening_inventory
            evidence['opening_inventory_certified']=True
            evidence['opening_inventory']=opening_inventory
            evidence['opening_hrs_marks']=[asdict(mark) for mark in marks]
            evidence['source_start_ms']=start_ms
            evidence['credited_opening_income']=[dict(event_id=event.event_id,kind=event.kind,amount=str(event.amount),occurred_at=event.occurred_at.isoformat()) for event in credited]
            evidence['opening_cash_definition']='current_allocation_plus_exact_current_period_hrs_net_income'
            evidence['funding_baseline_method']='retrospective_settled_sources'
            evidence['funding_baseline_known_at']=self._now()
            obs = LedgerObservation(as_of, segment, (), (), marks, as_of, snapshot['captured_at'], True, True)
            state = initialize_ledger(segment, allocation.amount+sum((event.amount for event in credited),Decimal(0)), obs)
            await connection.execute('''INSERT INTO trading.hrs_equity_segment
                (account_id,segment_id,inception,opening_cash,opening_allocation_sha256,opening_evidence,
                 allocation_audit_event_id,allocation_audit_baseline,allocation_audit_version)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8::jsonb,1)''', self.account, segment, as_of, state.cash_allocation,
                allocation.identity, canonical(evidence)[0],audit['event_id'],audit['baseline_json'])
            gate = evaluate_loss_gate(None, state.checkpoint, GateHistory((state.checkpoint,),as_of,as_of,True),
                                      allow_inception_segment=self.allow_inception)
            stored = await session.commit(state,gate.state,expected_version=None,checkpoint_id=f'{segment}:{end_ms}')
        else:
            if stored is None:
                raise EvidenceBlocked('segment_ledger_missing')
            state = stored.ledger
            if as_of <= state.as_of:
                raise EvidenceBlocked('observation_not_advanced')
            if number(anchor['allocation']['allocated_amount'],'opening_allocation')+sum((change.delta for change in audit['changes']),Decimal(0))!=allocation.amount:
                raise EvidenceBlocked('allocation_event_history_amount_mismatch')
            known={event.event_id for event in state.incomes}
            late=[event for event in events if event.event_id not in known and event.occurred_at<=state.as_of]
            if late or opening_revision is not None:
                existing_flows={flow.event_id for flow in state.cash_flows}
                if any('allocation:'+change.event_id not in existing_flows for change in audit['changes']):
                    raise EvidenceBlocked('reconciliation_allocation_changes_unsettled')
                captures=[]
                forecast_refs=[]
                query=f'SELECT as_of,evidence_sha256,{equity_payload_sql()} FROM trading.hrs_equity_evidence WHERE account_id=$1 AND segment_id=$2 AND as_of<=$3 ORDER BY available_at DESC'
                async for archived in connection.cursor(query,self.account,segment,as_of,prefetch=10):
                    payload=json.loads(archived['payload']) if isinstance(archived['payload'],str) else archived['payload']
                    if canonical(payload)[1]!=archived['evidence_sha256']:
                        raise EvidenceBlocked('funding_forecasts_ref_parent_hash_mismatch')
                    if 'capture' in payload and payload.get('result',{}).get('ledger_version') is not None:
                        ref=evidence_forecasts_ref(archived,account_id=self.account)
                        if ref is not None:forecast_refs.append(ref)
                        # Rebuild uses only these captured inventories/marks.
                        # Hash the entire original parent before retaining this
                        # smaller evaluated view; the stored parent is untouched.
                        retained={key:payload['capture'][key] for key in ('inventory','independent','local','marks','historical_mark_bars') if key in payload['capture']}
                        captures.append(dict(as_of=archived['as_of'],capture=retained,evidence_sha256=archived['evidence_sha256']))
                await verify_stored_prefixes(connection,forecast_refs,account_id=self.account)
                source=ReconciliationSource(self.account,segment,state.inception,effective_opening_cash,
                    LedgerObservation(as_of,segment,events,(),marks,as_of,snapshot['captured_at'],True,True),
                    state.cash_flows,await effective_checkpoints(connection,self.account,segment),tuple(captures),
                    tuple(fills),tuple(orders),self._now(),canonical(evidence)[1],opening_positions=self._opening_marks(anchor),opening_inventory=self._anchor_inventory,opening_revision=opening_revision)
                rebuilt=rebuild_history(stored,source,allow_inception_segment=self.allow_inception)
                bound_state=await self._saved_gap_latches(connection,rebuilt.gate.state,rebuilt.ledger,rebuilt.checkpoints,evidence)
                if bound_state!=rebuilt.gate.state:
                    bound_gate=evaluate_loss_gate(bound_state,rebuilt.ledger.checkpoint,
                        self._gate_history(list(rebuilt.checkpoints),fills,orders,rebuilt.ledger.inception),allow_inception_segment=self.allow_inception)
                    bound_proof=evidence.get('history_gap_bounds')
                    if bound_proof is None:
                        raise EvidenceBlocked('reconciliation_gap_bounds_missing')
                    # This receipt has not been appended yet. Bind its final
                    # gate and the exact newly available conservative proof.
                    final_receipt=dict(rebuilt.receipt,available_at=self._now(),
                        after_gate_sha256=canonical(bound_gate.state.to_dict())[1],
                        gap_bounds_receipts=sorted(item['receipt_sha256'] for item in bound_proof['receipts']),
                        gap_bounds_valuation_sha256=bound_proof['valuation_sha256'],
                        gap_bounds_valuation_available_at=bound_proof['valuation_available_at'])
                    rebuilt=RebuiltHistory(rebuilt.ledger,bound_gate,rebuilt.checkpoints,final_receipt)
                stored=await activate_reconciliation(connection,self.account,stored,rebuilt)
                gate=rebuilt.gate
                receipt_sha=canonical(rebuilt.receipt)[1]
                result=dict(ready=gate.ready,allowed=gate.allow_new_risk,reasons=list(gate.reasons),
                    window_label=gate.window_label,qualified_30_day=gate.qualified_30_day,ledger_version=stored.version,
                    reconciliation_receipt_sha256=receipt_sha)
                evidence['result']=result
                evidence['reconciliation_receipt_sha256']=receipt_sha
                evidence['available_at']=self._now()
                return await self._projection(connection,revision,result,evidence,
                    budget_sources=(stored.ledger,gate.state,rebuilt.checkpoints))
            events_flow=self._allocation_flows(state,audit['changes'],events,fills,orders,as_of)
            if state.cash_allocation+sum((flow.amount for flow in events_flow),Decimal(0))!=effective_opening_cash+sum((change.delta for change in audit['changes']),Decimal(0)):
                raise EvidenceBlocked('allocation_event_history_unrecorded_flow')
            checkpoints = list(await effective_checkpoints(connection,self.account,segment))
            midnight = datetime.combine(state.as_of.astimezone(SHANGHAI).date()+timedelta(days=1),time.min,SHANGHAI)
            while midnight < as_of:
                boundary = historical_boundary_observation(state,midnight,self._now(),fills,orders,events,coverage_complete=True,opening_inventory=self._anchor_inventory,historical_bars=snapshot.get('historical_mark_bars'),account=self.account)
                boundary = LedgerObservation(boundary.as_of,segment,boundary.incomes,
                    tuple(flow for flow in events_flow if flow.occurred_at <= midnight),boundary.positions,midnight,midnight,True,True)
                state = reconcile_ledger(state,boundary)
                history = self._gate_history(checkpoints+[state.checkpoint],fills,orders,state.inception)
                boundary_gate = evaluate_loss_gate(stored.gate,state.checkpoint,history,allow_inception_segment=self.allow_inception)
                stored = await session.commit(state,boundary_gate.state,expected_version=stored.version,
                                              checkpoint_id=f'{segment}:{int(midnight.timestamp()*1000)}')
                checkpoints.append(state.checkpoint)
                evidence['reconstructed_boundaries'].append(dict(effective_at=midnight,available_at=self._now(),source='complete_fill_inventory_and_actual_mark_bar' if boundary.positions else 'complete_flat_fill_income_path'))
                midnight += timedelta(days=1)
            obs = LedgerObservation(as_of,segment,events,events_flow,marks,as_of,snapshot['captured_at'],True,True)
            state = reconcile_ledger(state,obs)
            samples = checkpoints+[state.checkpoint]
            # Exact rolling endpoint may be reconstructed from the genuine initial
            # flat segment, with all already-certified cash flows preserved.
            rolling_start = as_of-timedelta(days=30)
            if rolling_start >= state.inception and not any(cp.as_of==rolling_start for cp in samples):
                base_obs=LedgerObservation(state.inception,segment,(),(),self._opening_marks(anchor),state.inception,state.inception,True,True)
                base=initialize_ledger(segment,effective_opening_cash,base_obs)
                try:
                    historical=historical_boundary_observation(base,rolling_start,self._now(),fills,orders,events,coverage_complete=True,opening_inventory=self._anchor_inventory,historical_bars=snapshot.get('historical_mark_bars'),account=self.account)
                    historical=LedgerObservation(rolling_start,segment,historical.incomes,
                        tuple(flow for flow in state.cash_flows if flow.occurred_at<=rolling_start),historical.positions,rolling_start,rolling_start,True,True)
                    samples.append(reconcile_ledger(base,historical).checkpoint)
                    samples.sort(key=lambda cp:cp.as_of)
                    evidence['reconstructed_boundaries'].append(dict(effective_at=rolling_start,available_at=self._now(),source='complete_fill_inventory_and_actual_mark_bar' if historical.positions else 'complete_flat_fill_income_path'))
                except EvidenceBlocked:
                    pass  # Full qualification stays false; no historical mark is invented.
            try:
                backfill = await self._reviewed_history(connection,stored,state,checkpoints,samples,fills,orders,evidence)
            except EvidenceBlocked as exc:
                log.warning('hrs_history_gap_backfill_blocked', reason=str(exc))
                backfill = None
            if backfill is None:
                try:
                    backfill=await self._automatic_history(connection,stored,state,checkpoints,samples,fills,orders,evidence)
                except EvidenceBlocked as exc:
                    evidence['automatic_history_gap_blocked']=str(exc)
                    log.warning('hrs_automatic_history_gap_blocked',reason=str(exc))
            if backfill is not None:
                stored = await activate_reconciliation(connection,self.account,stored,backfill)
                gate = backfill.gate
                evidence['history_gap_receipt_sha256'] = canonical(backfill.receipt)[1]
            else:
                history = self._gate_history(samples,fills,orders,state.inception)
                prior=await self._saved_gap_latches(connection,stored.gate,state,samples,evidence)
                gate = evaluate_loss_gate(prior,state.checkpoint,history,allow_inception_segment=self.allow_inception)
                stored = await session.commit(state,gate.state,expected_version=stored.version,checkpoint_id=f'{segment}:{end_ms}')
        result=dict(ready=gate.ready,allowed=gate.allow_new_risk,reasons=list(gate.reasons),
                    window_label=gate.window_label,qualified_30_day=gate.qualified_30_day,ledger_version=stored.version)
        evidence['result']=result
        budget_samples=tuple(await effective_checkpoints(connection,self.account,segment))
        await self._saved_gap_latches(connection,gate.state,stored.ledger,budget_samples,evidence)
        evidence['available_at']=self._now()
        return await self._projection(connection,revision,result,evidence,
            budget_sources=(stored.ledger,gate.state,budget_samples))

    async def _deny(self, reason):
        now=self._now()
        result=dict(ready=False,allowed=False,reasons=[reason])
        evidence=dict(account_id=self.account,segment_id=None,as_of=now,available_at=now,result=result)
        # Denial must still publish when the income guard itself is unresolved.
        async with self.db.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute('SELECT pg_advisory_xact_lock(hashtextextended($1,7183))',self.account)
                return await self._projection(connection,0,result,evidence)

    async def refresh(self, *, background=False):
        async with self._refresh_lock:
            # A foreground scan may have completed while this background attempt
            # waited for the lock. Foreground callers remain immediately eligible.
            if (background and self._last_refresh_completed is not None
                    and monotonic() - self._last_refresh_completed < self.refresh_seconds):
                return None
            try:
                if self.db.pool is None:
                    await self.db.connect()
                bootstrap=await self.db.fetch_one('SELECT * FROM trading.hrs_equity_segment WHERE account_id=$1',self.account)
                acceptance=await self._history_acceptance()
                snapshot=await self._capture()
                end_ms=int(snapshot['captured_at'].timestamp()*1000)
                if bootstrap:
                    saved=json.loads(bootstrap['opening_evidence']) if isinstance(bootstrap['opening_evidence'],str) else bootstrap['opening_evidence']
                    start_ms=saved.get('source_start_ms',int(bootstrap['inception'].timestamp()*1000))
                else:
                    period=datetime.combine(snapshot['captured_at'].astimezone(SHANGHAI).date().replace(day=1),time.min,SHANGHAI)
                    start_ms=int(period.timestamp()*1000)
                    symbols=[row['symbol'] for row in snapshot['inventory'] if number(row.get('positionAmt'),'position_quantity')!=0]
                    if symbols:
                        rows=await self.db.fetch_all("SELECT executed_at FROM trading.trade_records WHERE account_id=$1 AND symbol=ANY($2::text[]) AND order_type IN ('LIMIT','MARKET') AND realized_pnl IS NULL AND status NOT IN ('CANCELED','EXPIRED','CLOSED')",self.account,symbols)
                        for row in rows:
                            at=row['executed_at']
                            if at is None:
                                raise EvidenceBlocked('opening_entry_bound_missing')
                            at=at.replace(tzinfo=SHANGHAI) if at.tzinfo is None else at
                            start_ms=min(start_ms,int(at.timestamp()*1000))
                origin=bootstrap['inception'] if bootstrap else snapshot['captured_at']
                credit_period=datetime.combine(origin.astimezone(SHANGHAI).date().replace(day=1),time.min,SHANGHAI)
                snapshot['income_start_ms']=int(credit_period.timestamp()*1000)
                if acceptance is not None:
                    start_ms=int(acceptance.classic_flat_at.timestamp()*1000)
                    snapshot['current_path_from']=acceptance.classic_flat_at
                # 账本起点 start_ms 不变；API 采集起点 collection_start：
                # - 已切换的经典账户只重读近期窗口，更早区间依赖独立采集器的游标证明。
                # - PM 即使已预设切点也要完整采集期初前成交，否则切换后无法重放。
                #   _collect 和 _opening_fill_prefixes 仍把 PM 查询上界限制在切点前。
                cutover = account_cutover_ms(self.account)
                if cutover is not None and getattr(self.api, 'use_unified_account', True) is False:
                    # 经典账户：收敛到新鲜窗口 + 传非 None 给下游（启用覆盖守卫）
                    collection_start = max(start_ms, end_ms - self.fresh_window_ms)
                    _downstream_collection_start = collection_start
                else:
                    # PM 账户：HRS 自己就是唯一游标写者，无连续采集器，
                    # 下游覆盖守卫和 api_left 收敛必须被跳过，恢复全量旧行为
                    collection_start = start_ms
                    _downstream_collection_start = None
                collection=await self._collect(start_ms, collection_start, end_ms, snapshot)
                await self._opening_fill_prefixes(snapshot, start_ms, end_ms, _downstream_collection_start)
                await self._authenticate_order_owners(snapshot, start_ms, end_ms, _downstream_collection_start)
                await self._funding_publication_evidence(snapshot,start_ms if acceptance is not None else snapshot['income_start_ms'],end_ms)
                await self._historical_marks(bootstrap,snapshot)
                async with self._locked() as connection:
                    if acceptance is None:
                        result=await self._commit(connection,bootstrap,snapshot,collection,start_ms,end_ms)
                    else:
                        result=await self._commit_accepted_history(connection,bootstrap,snapshot,collection,start_ms,end_ms,acceptance)
                if self.recorder is not None:
                    await self.recorder.record(self.recorder.run_id,'equity_gate',result,as_of=result['as_of'],available_at=self._now())
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason=str(exc) if isinstance(exc,(LedgerNotReady,RepositoryConflict,HistoryAcceptanceError)) else type(exc).__name__
                phase=getattr(exc,'hrs_equity_phase','source_refresh')
                if phase not in ('pool_acquire','income_session_lock','account_policy_session_lock',
                                 'repeatable_read_begin','loss_gate_xact_lock','income_integrity_check','locked_commit'):
                    phase='source_refresh'
                log.warning('hrs_equity_not_ready',reason=reason,phase=phase)
                try:
                    return await self._deny(reason)
                except Exception as publication_error:
                    # Missing/stale projection already denies entry. Never return
                    # a cached authorization after failure to publish denial.
                    log.error('hrs_equity_denial_not_persisted',error_type=type(publication_error).__name__)
                    return dict(ready=False,allowed=False,reasons=[reason,'projection_publication_failed'],
                                as_of=None,valid_until=None,policy_revision=0,evidence_sha256=None)
            finally:
                self._last_refresh_completed = monotonic()
