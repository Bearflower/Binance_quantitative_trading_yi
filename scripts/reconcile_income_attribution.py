"""Shadow-first, exact-evidence reconciliation of exchange income owners.

Default CLI mode only reads and prints a JSON manifest. ``--apply`` is gated by
complete fact cursors and immutable-row checks inside one database transaction.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from copy import deepcopy
from contextlib import redirect_stdout
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
import json
import hashlib
import os
import sys
import time

from shared.binance_account_mode import configured_pm, verify_cutover_ledger
from shared.accounting.derived_attribution import derive_income
from shared.accounting.economic_ledger import INCOME_TYPES, FUNDING_TYPES, coverage_gaps, income_windows
from shared.accounting.account_cutover import (FILL_SOURCES, INCOME_SOURCES, account_cutover_ms, coverage_watermark, observed_symbol_windows, order_epoch)
from shared.accounting.historical_funding import recover_from_checkpoint
from shared.accounting.order_evidence import resolve_order_owner
from shared.accounting.position_replay import replay_position
from scripts.audit_algo_attribution import _CLASSIC_CONDITIONS, _fetch_links
from scripts.export_execution_facts import _build_client_from_env
from scripts.report_economic_ledger import month_window_ms


_INCOME_SQL = """SELECT account_id, symbol, tran_id, income_type, income, asset,
trade_id, event_time_utc FROM trading.execution_fact_income WHERE account_id=$1
AND event_time_utc >= $2 AND event_time_utc < $3
AND income_type IN ('REALIZED_PNL','COMMISSION','FUNDING_FEE','SPECIAL_FUNDING_FEE')"""
_FILL_SQL = """SELECT account_id, symbol, trade_id, order_id, side, qty,
commission, commission_asset, realized_pnl, trade_time_utc
FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=ANY($2::text[])
AND ((trade_time_utc >= $3 AND trade_time_utc < $4)
OR trade_id = ANY($5::bigint[]))"""
_TRADE_SQL = """SELECT id, account_id, symbol, order_id, strategy, executed_at
FROM trading.trade_records WHERE account_id=$1 AND order_id IS NOT NULL
AND order_id = ANY($2::text[])"""
_CONDITION_SQL = """SELECT account_id, symbol, algo_id, strategy_name
FROM btc_eth.condition_orders WHERE account_id=$1 AND symbol=ANY($2::text[])
AND algo_id IS NOT NULL AND ($3::bigint IS NULL OR created_at < to_timestamp($3::double precision / 1000)::timestamp)"""
_MANUAL_SQL = """SELECT account_id, income_type, tran_id, strategy, symbol, income,
asset, event_time_utc FROM trading.reviewed_income_attribution WHERE account_id=$1
AND event_time_utc >= $2 AND event_time_utc < $3"""
_EXISTING_SQL = """SELECT account_id, income_type, tran_id, strategy, symbol, income,
asset, event_time_utc, method, evidence, algorithm_version
FROM trading.derived_income_attribution WHERE account_id=$1
AND event_time_utc >= $2 AND event_time_utc < $3"""
_BASELINE_SQL = """SELECT account_id, symbol, flat_at, exchange_qty, evidence
FROM trading.position_flat_baseline WHERE account_id=$1
AND symbol=ANY($2::text[]) AND flat_at <= $3
ORDER BY symbol, flat_at DESC"""
_CURSOR_SQL = """SELECT source, account_id, income_type, symbol, window_start_ms,
covered_until_ms, page_complete, request_status
FROM trading.execution_fact_cursor WHERE account_id=$1
AND window_start_ms < $3 AND covered_until_ms >= $2"""


def _key(row):
    return (str(row["account_id"]), str(row["income_type"]), str(row["tran_id"]))


def _identity_matches(left, right):
    return (_key(left) == _key(right)
            and str(left["symbol"]) == str(right["symbol"])
            and str(left["asset"]) == str(right["asset"])
            and left["event_time_utc"] == right["event_time_utc"]
            and Decimal(str(left["income"])) == Decimal(str(right["income"])))


def _json_equal(left, right):
    if isinstance(left, str):
        left = json.loads(left)
    if isinstance(right, str):
        right = json.loads(right)
    return left == right


def _stable_order_evidence(proof):
    if isinstance(proof, str):
        proof = json.loads(proof)
    if isinstance(proof, dict) and proof.get("source_kind") in ("pm_algo_link", "classic_algo_link"):
        return {key: value for key, value in proof.items() if key != "trade_record_ids"}
    return proof


def _same_derivation(old, new):
    if old.get("method") != new["method"] or old.get("algorithm_version") != new["algorithm_version"]:
        return False
    left, right = old.get("evidence"), new["evidence"]
    if isinstance(left, str):
        left = json.loads(left)
    if new["method"] == "exact_order" and isinstance(left, dict):
        left = {**left, "order_evidence": _stable_order_evidence(left.get("order_evidence"))}
        right = {**right, "order_evidence": _stable_order_evidence(right.get("order_evidence"))}
    if new["method"] == "verified_position_interval" and isinstance(left, dict):
        left = {key: value for key, value in left.items()
                if key not in {"verification_cutoff", "verification_qty"}}
        right = {key: value for key, value in right.items()
                 if key not in {"verification_cutoff", "verification_qty"}}
    return _json_equal(left, right)


def verified_fact_cutoff(cursors, account_id, start_ms, target_ms, symbols):
    """Return the common contiguous exchange-fact watermark."""
    streams = [(INCOME_SOURCES, kind, None, left) for kind, left in income_windows(start_ms,target_ms)]
    streams.extend((FILL_SOURCES, None, symbol, start_ms) for symbol in symbols)
    return min(coverage_watermark(cursors, account_id, left, target_ms, sources, kind, symbol)
               for sources, kind, symbol, left in streams)


async def verified_position_at_cutoff(client, symbol, cutoff_ms):
    """用持仓快照和观察间隔的成交历史证明水位时的持仓。"""
    pm = getattr(client, "use_unified_account", True) is not False
    cutover = account_cutover_ms(os.environ.get("TRADE_ACCOUNT_ID", "default"))
    if not pm and (cutover is None or cutoff_ms < cutover):
        return None, "position_snapshot_crosses_account_mode", None
    if pm:
        positions = await client._request("GET", "/papi/v1/um/positionRisk", {}, signed=True)
        observed_ms = int(time.time() * 1000)
    else:
        # One exact cutoff shares one signed account inventory. Keep its real
        # observation timestamp: subsequent symbols must not relabel it as newer.
        cached = getattr(client, '_attribution_position_snapshot', None)
        now_ms = int(time.time() * 1000)
        if (isinstance(cached, tuple) and cached[0] == cutoff_ms
                and 0 <= now_ms-cached[1] <= 15000):
            _, observed_ms, positions = cached
        else:
            positions = await client.get_position()
            observed_ms = int(time.time() * 1000)
            client._attribution_position_snapshot = (cutoff_ms, observed_ms, positions)
        # Absence in an account inventory cannot prove a flat symbol. Ask for
        # an explicit symbol row, retaining the original fail-closed check below.
        if isinstance(positions, list) and not any(row.get('symbol') == symbol for row in positions):
            positions = await client.get_position(symbol)
            observed_ms = int(time.time() * 1000)
    if not isinstance(positions, list) or observed_ms <= cutoff_ms:
        return None, "position_snapshot_invalid", None
    if observed_ms - cutoff_ms > 6 * 24 * 60 * 60 * 1000:
        return None, "post_cutoff_gap_too_wide", None
    matching = [row for row in positions if row.get("symbol") == symbol]
    if not pm and (len(matching) != 1 or matching[0].get("positionSide") != "BOTH"):
        return None, "classic_position_unproven", None
    if len(matching) > 1 or any(row.get("positionSide", "BOTH") != "BOTH" for row in matching):
        return None, "hedge_or_duplicate_position", None
    try:
        qty = Decimal(str(matching[0]["positionAmt"])) if matching else Decimal(0)
    except (KeyError, ValueError, ArithmeticError):
        return None, "position_quantity_invalid", None
    if not qty.is_finite():
        return None, "position_quantity_invalid", None
    gap = await client._request("GET", "/papi/v1/um/userTrades" if pm else "/fapi/v1/userTrades",
                                {"symbol": symbol, "startTime": cutoff_ms,
                                 "endTime": observed_ms, "limit": 1000}, signed=True)
    if not isinstance(gap, list) or len(gap) >= 1000:
        return None, "post_cutoff_fill_coverage_incomplete", None
    if gap:
        return None, "post_cutoff_fill", None
    proof = {"snapshot_observed_ms": observed_ms, "cutoff_ms": cutoff_ms,
             "position_side": "BOTH", "gap_trade_count": 0,
             "position_payload_sha256": hashlib.sha256(json.dumps(
                 matching, sort_keys=True, default=str).encode()).hexdigest()}
    return qty, None, proof


def _order_map(account_id, symbol, fills, trade_records, algo_links, condition_orders):
    """按 order_id 归属每笔成交的订单策略（Patch B-3：预分组消除 O(fills×trades) 重扫）。

    旧实现对每个 fill 重扫全部 trade_records / algo_links 求 epoch 子集，
    在 serializable 事务内随 fills×trades 线性放大。这里把 trade_records 按 epoch、
    algo_links 按 account_mode 各预分组一次（与 fill 无关，每调用只算一遍），
    同一 (epoch) 子集供该 epoch 下所有 fill 复用。返回结构（rows/by_id 字典）、
    classic side 相反跳过语义、歧义检测结果均与旧实现逐字段一致。
    """
    rows, by_id = {}, {}
    cutover = account_cutover_ms(account_id)
    # 预分组：trade_records 按 epoch、algo_links 按 account_mode，避免每个 fill 重扫。
    trades_by_epoch = {}
    for tr in trade_records:
        ep = order_epoch(tr.get("executed_at"), cutover)
        if ep is not None:
            trades_by_epoch.setdefault(ep, []).append(tr)
    links_by_mode = {}
    for lk in algo_links:
        mode = lk.get("account_mode", "pm")
        links_by_mode.setdefault(mode, []).append(lk)
    for fill in fills:
        order_id = fill.get("order_id")
        if order_id is None:
            continue
        epoch = order_epoch(fill.get("trade_time_utc"), cutover)
        if epoch is None:
            continue
        scoped_trades = trades_by_epoch.get(epoch, [])
        scoped_links = links_by_mode.get(epoch, [])
        if epoch == "classic" and any(
            str(row.get("actual_order_id")) == str(order_id) and row.get("symbol") == symbol
            and row.get("side") != fill.get("side") for row in scoped_links
        ):
            continue
        strategy, proof = resolve_order_owner(account_id, symbol, order_id,
                                               scoped_trades, scoped_links, condition_orders)
        if strategy is None:
            continue
        row = {"account_id": account_id, "symbol": symbol,
               "order_id": int(order_id), "strategy": strategy,
               "source_kind": proof["source_kind"],
               "source_id": str(proof.get("algo_id") or proof.get("source_ids", [""])[0]),
               "evidence": proof}
        rows[(account_id, symbol, str(order_id))] = row
        by_id[str(order_id)] = row
    return rows, by_id


def build_replay_by_symbol(account_id, baselines, fills, trade_records,
                           algo_links, condition_orders, exchange_qty,
                           coverage_end, fill_coverage):
    """Replay only from an existing exchange-confirmed zero baseline."""
    result = {}
    for symbol, baseline in baselines.items():
        scoped = [row for row in fills if str(row.get("account_id")) == account_id
                  and str(row.get("symbol")) == symbol
                  and baseline["flat_at"] < row.get("trade_time_utc", baseline["flat_at"]) < coverage_end]
        _, owners = _order_map(account_id, symbol, scoped, trade_records,
                                algo_links, condition_orders)
        result[(account_id, symbol)] = replay_position(
            baseline, scoped, owners, coverage_end, exchange_qty[symbol],
            coverage_complete=fill_coverage.get(symbol, False))
    return result


def plan_reconciliation(incomes, fills, trade_records, algo_links,
                        condition_orders, manual_rows, existing_rows,
                        replay_by_symbol):
    """Build candidates without database or exchange side effects."""
    planner = snapshot_planner(fills, trade_records, algo_links, condition_orders, replay_by_symbol)
    return planner(incomes, manual_rows, existing_rows)


def snapshot_planner(fills, trade_records, algo_links, condition_orders, replay_by_symbol, *, incremental=False):
    """One transaction only. Cache scope lookups, never income or owner decisions."""
    by_symbol = defaultdict(list)
    for fill in fills:
        by_symbol[(str(fill["account_id"]), str(fill["symbol"]))].append(fill)
    # One immutable source snapshot per plan. Never reuse owners across
    # calls, accounts, symbols, or the PM / classic account cutover.
    scopes = {}
    def page(incomes, manual_rows, existing_rows):
        manual = {_key(row): row for row in manual_rows}
        existing = {_key(row): row for row in existing_rows}
        order_rows, derived_rows, rejected, conflicts = {}, [], [], []
        for income in incomes:
            account, symbol = str(income["account_id"]), str(income["symbol"])
            cutover = account_cutover_ms(account)
            epoch = order_epoch(income.get("event_time_utc"), cutover)
            scope = (account, symbol, epoch)
            if scope not in scopes:
                scoped_fills = [fill for fill in by_symbol[(account, symbol)]
                                if epoch and order_epoch(fill.get("trade_time_utc"), cutover) == epoch]
                by_trade = {str(fill["trade_id"]): fill for fill in scoped_fills}
                scoped_rows, order_evidence = _order_map(
                    account, symbol, scoped_fills, trade_records, algo_links, condition_orders)
                scopes[scope] = by_trade, scoped_rows, order_evidence
            by_trade, scoped_rows, order_evidence = scopes[scope]
            # Preserve last-writer order for keys shared across epochs.
            order_rows.update(scoped_rows)
            replay = replay_by_symbol.get((account, symbol))
            key = _key(income)
            old = existing.get(key)
            if (incremental and key not in manual and old and old.get("method") == "verified_position_interval"
                    and income["income_type"] in FUNDING_TYPES):
                def unchanged(strategy):
                    return str(old["strategy"]) == strategy and _identity_matches(old, income)
                derived, reason = derive_income(income, by_trade, order_evidence, replay,
                                                 check_existing=unchanged)
                if reason == "existing_interval_reverified":
                    continue
            else:
                derived, reason = derive_income(income, by_trade, order_evidence, replay)
            if derived is None:
                rejected.append({"account_id": account, "income_type": income["income_type"],
                                 "tran_id": str(income["tran_id"]), "symbol": symbol,
                                 "reason": reason})
                continue
            key = _key(income)
            reviewed = manual.get(key)
            if reviewed:
                if not _identity_matches(reviewed, income) or str(reviewed["strategy"]) != derived["strategy"]:
                    conflicts.append({"account_id": account, "income_type": key[1],
                                      "tran_id": key[2], "reason": "manual_owner_conflict"})
                continue
            old = existing.get(key)
            if old:
                if not _identity_matches(old, derived) or str(old["strategy"]) != derived["strategy"]:
                    conflicts.append({"account_id": account, "income_type": key[1],
                                      "tran_id": key[2], "reason": "derived_owner_conflict"})
                elif old["method"] != "verified_position_interval" and not _same_derivation(old, derived):
                    conflicts.append({"account_id": account, "income_type": key[1],
                                      "tran_id": key[2], "reason": "derived_evidence_conflict"})
                continue
            if derived["method"] == "exact_order":
                # Keep mutable ownership evidence private to each new income.
                derived["evidence"]["order_evidence"] = deepcopy(derived["evidence"]["order_evidence"])
            derived_rows.append(derived)
        return {"order_rows": list(order_rows.values()), "derived_rows": derived_rows,
                "rejected": rejected, "conflicts": conflicts,
                "examined": len(incomes)}
    return page


def apply_plan(connection, plan, *, coverage_complete):
    """Preflight synchronously, then return an atomic async writer coroutine."""
    if plan["conflicts"]:
        raise ValueError("owner conflict blocks attribution writes")
    if not coverage_complete:
        raise ValueError("fact cursor coverage incomplete")

    async def commit():
        async with connection.transaction(isolation="serializable"):
            for row in plan.get("baseline_rows", []):
                await connection.execute(
                    "INSERT INTO trading.position_flat_baseline "
                    "(account_id,symbol,flat_at,exchange_qty,evidence) "
                    "VALUES ($1,$2,$3,0,$4::jsonb) ON CONFLICT DO NOTHING",
                    row["account_id"], row["symbol"], row["flat_at"],
                    json.dumps(row["evidence"], sort_keys=True))
                saved = await connection.fetchrow(
                    "SELECT exchange_qty,evidence FROM trading.position_flat_baseline "
                    "WHERE account_id=$1 AND symbol=$2 AND flat_at=$3",
                    row["account_id"], row["symbol"], row["flat_at"])
                if not saved or Decimal(str(saved["exchange_qty"])) != 0 or not _json_equal(saved["evidence"], row["evidence"]):
                    raise ValueError("immutable flat baseline conflict")
            for row in plan["order_rows"]:
                await connection.execute(
                    "INSERT INTO trading.order_strategy_evidence "
                    "(account_id,symbol,order_id,strategy,source_kind,source_id,evidence) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb) ON CONFLICT DO NOTHING",
                    row["account_id"], row["symbol"], row["order_id"], row["strategy"],
                    row["source_kind"], row["source_id"], json.dumps(row["evidence"], sort_keys=True))
                saved = await connection.fetchrow(
                    "SELECT strategy,source_kind,source_id,evidence FROM trading.order_strategy_evidence "
                    "WHERE account_id=$1 AND symbol=$2 AND order_id=$3",
                    row["account_id"], row["symbol"], row["order_id"])
                if (not saved or saved["strategy"] != row["strategy"]
                        or saved["source_kind"] != row["source_kind"]
                        or saved["source_id"] != row["source_id"]
                        or not _json_equal(_stable_order_evidence(saved["evidence"]),
                                           _stable_order_evidence(row["evidence"]))):
                    raise ValueError("immutable order evidence conflict")
            for row in plan["derived_rows"]:
                fact = await connection.fetchrow(
                    "SELECT account_id,income_type,tran_id,symbol,income,asset,event_time_utc "
                    "FROM trading.execution_fact_income WHERE account_id=$1 AND income_type=$2 AND tran_id=$3",
                    row["account_id"], row["income_type"], row["tran_id"])
                if not fact or not _identity_matches(fact, row):
                    raise ValueError("exchange income identity changed")
                manual = await connection.fetchrow(
                    "SELECT account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc "
                    "FROM trading.reviewed_income_attribution WHERE account_id=$1 AND income_type=$2 AND tran_id=$3",
                    row["account_id"], row["income_type"], row["tran_id"])
                if manual:
                    if not _identity_matches(manual, row) or manual["strategy"] != row["strategy"]:
                        raise ValueError("manual owner conflict")
                    continue
                await connection.execute(
                    "INSERT INTO trading.derived_income_attribution "
                    "(account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc,method,evidence,algorithm_version) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11) ON CONFLICT DO NOTHING",
                    row["account_id"], row["income_type"], row["tran_id"], row["strategy"],
                    row["symbol"], row["income"], row["asset"], row["event_time_utc"],
                    row["method"], json.dumps(row["evidence"], sort_keys=True), row["algorithm_version"])
                saved = await connection.fetchrow(
                    "SELECT account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc,method,evidence,algorithm_version "
                    "FROM trading.derived_income_attribution WHERE account_id=$1 AND income_type=$2 AND tran_id=$3",
                    row["account_id"], row["income_type"], row["tran_id"])
                if (not saved or not _identity_matches(saved, row)
                        or saved["strategy"] != row["strategy"]
                        or saved["method"] != row["method"]
                        or saved["algorithm_version"] != row["algorithm_version"]
                        or not _json_equal(saved["evidence"], row["evidence"])):
                    raise ValueError("immutable derived owner conflict")
        return {"order_rows_seen": len(plan["order_rows"]),
                "income_rows_seen": len(plan["derived_rows"])}
    return commit()


async def historical_funding(connection, account, end):
    """Retry outstanding funding across calendar months using immutable local facts."""
    from shared.accounting.historical_funding import recover
    events = await connection.fetch("""
        SELECT i.* FROM trading.execution_fact_income i
        WHERE i.account_id=$1 AND i.event_time_utc<$2 AND i.income_type IN ('FUNDING_FEE','SPECIAL_FUNDING_FEE')
          AND i.asset='USDT'
          AND NOT EXISTS (SELECT 1 FROM trading.reviewed_income_attribution r
              WHERE (r.account_id,r.income_type,r.tran_id)=(i.account_id,i.income_type,i.tran_id))
          AND NOT EXISTS (SELECT 1 FROM trading.derived_income_attribution d
              WHERE (d.account_id,d.income_type,d.tran_id)=(i.account_id,i.income_type,i.tran_id))
          AND NOT EXISTS (SELECT 1 FROM trading.hrs_income_attribution h
              WHERE (h.account_id,h.tran_id)=(i.account_id,i.tran_id))
        ORDER BY i.event_time_utc""", account, end)
    result, pending = [], []
    for event in events:
        symbol, stamp = event['symbol'], event['event_time_utc']
        anchor = await connection.fetchrow("""
            SELECT * FROM trading.position_flat_baseline WHERE account_id=$1 AND symbol=$2
            AND flat_at>$3 AND flat_at<=$4 AND exchange_qty=0 ORDER BY flat_at LIMIT 1""",
            account, symbol, stamp, datetime.now(timezone.utc))
        reason = 'later_flat_anchor_missing'
        if anchor:
            stop = anchor['flat_at']
            fills = await connection.fetch("""SELECT * FROM trading.execution_fact_fill
                WHERE account_id=$1 AND symbol=$2 AND trade_time_utc<=$3 ORDER BY trade_time_utc,trade_id""",
                account, symbol, stop)
            reason = 'anchor_fill_collision'
            if fills and fills[-1]['trade_time_utc'] != stop:
                owners = await connection.fetch("""SELECT * FROM trading.order_strategy_evidence
                    WHERE account_id=$1 AND symbol=$2""", account, symbol)
                cursors = await connection.fetch(_CURSOR_SQL, account,
                    int(fills[0]['trade_time_utc'].timestamp()*1000), int(stop.timestamp()*1000))
                row, reason = recover(event, anchor, fills, {str(o['order_id']):o for o in owners}, cursors)
                earlier = await connection.fetchrow("""SELECT * FROM trading.position_flat_baseline
                    WHERE account_id=$1 AND symbol=$2 AND flat_at<$3 ORDER BY flat_at DESC LIMIT 1""",
                    account, symbol, stamp)
                if earlier:
                    begin = earlier['flat_at']
                    forward_fills = [f for f in fills if begin < f['trade_time_utc'] < stop]
                    owner_map = {str(o['order_id']): o for o in owners}
                    complete = 'fills:' + symbol not in coverage_gaps(cursors, account,
                        int(begin.timestamp()*1000), int(stop.timestamp()*1000), {symbol})
                    if complete:
                        forward = replay_position(earlier, forward_fills, owner_map, stop, 0)
                        candidate, forward_reason = derive_income(event, {}, owner_map, forward)
                        if candidate and row and candidate['strategy'] != row['strategy']:
                            raise ValueError('independent funding replays disagree')
                        if not forward.verified:
                            row, reason = None, forward.reason
                        elif candidate:
                            row = candidate
                if row:
                    result.append(row)
                    continue
        pending.append(dict(symbol=symbol, income_type=event['income_type'], tran_id=str(event['tran_id']), reason=reason,
                            event_time=stamp.isoformat(), anchor=anchor['flat_at'].isoformat() if anchor else None))
    return result, pending


async def _run(month, account_id, apply, requested_end_ms=None):
    from shared.database import DatabaseManager

    password = os.environ.get("DATABASE_PASSWORD")
    if not password:
        raise RuntimeError("DATABASE_PASSWORD is required")
    if account_id != os.environ.get("TRADE_ACCOUNT_ID", "default") or not account_id.strip():
        raise ValueError("归属账户必须与签名账户配置一致")
    start_ms, calendar_end = month_window_ms(month)
    latest_safe_ms = int(time.time() * 1000) - 1000
    if requested_end_ms is not None and requested_end_ms > latest_safe_ms:
        raise ValueError("end-ms is later than the safe observation time")
    target_ms = min(calendar_end, requested_end_ms or latest_safe_ms)
    pm = configured_pm()
    cutover = account_cutover_ms(account_id)
    if not pm:
        if cutover is None:
            raise ValueError("经典账户归属核对缺少切换时间")
        start_ms = max(start_ms, cutover)
    elif cutover is not None:
        target_ms = min(target_ms, cutover)
    if start_ms >= target_ms:
        raise ValueError("month has not started")
    start = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
    window = dict(account_mode="pm" if pm else "classic", cutover_ms=cutover, window_start_ms=start_ms)
    db = DatabaseManager(host=os.environ.get("DATABASE_HOST", "localhost"),
                         port=int(os.environ.get("DATABASE_PORT", "5432")),
                         database=os.environ.get("DATABASE_NAME", "trading_platform"),
                         user=os.environ.get("DATABASE_USER", "trading_user"),
                         password=password, min_pool_size=1, max_pool_size=2)
    await db.connect()
    client = None
    try:
        if not pm:
            client, code = _build_client_from_env()
            if client is None:
                raise RuntimeError(f"账户签名客户端不可用: {code}")
            await verify_cutover_ledger(client, db)
        if requested_end_ms is None:
            target = datetime.fromtimestamp(target_ms / 1000, timezone.utc)
            async with db.pool.acquire() as connection:
                async with connection.transaction(isolation="repeatable_read", readonly=True):
                    preliminary = [dict(row) for row in await connection.fetch(
                        _INCOME_SQL, account_id, start, target)]
                    preliminary_cursors = [dict(row) for row in await connection.fetch(
                        _CURSOR_SQL, account_id, start_ms, target_ms)]
                    # A completed backfill cursor can belong to a symbol with
                    # no activity this month. Only observed account facts define
                    # which symbol streams have to reach the common watermark.
                    preliminary_fills = await connection.fetch(
                        "SELECT symbol,trade_time_utc FROM trading.execution_fact_fill "
                        "WHERE account_id=$1 AND trade_time_utc >= $2 AND trade_time_utc < $3",
                        account_id, start, target)
            preliminary_symbols = {r["symbol"] for r in preliminary_fills if r.get("symbol")}
            for left, right, active in observed_symbol_windows(account_id, start_ms, target_ms,
                                                              preliminary, preliminary_fills):
                end_ms = verified_fact_cutoff(preliminary_cursors, account_id, left, right, active)
                if end_ms < right:
                    break
        else:
            end_ms = target_ms
        if end_ms <= start_ms:
            if apply:
                raise ValueError("fact cursor coverage incomplete")
            return {**window, "account_id": account_id, "month": month, "mode": "shadow",
                    "status": "waiting_for_fact_coverage", "examined": 0,
                    "income_candidates": 0, "rejected": [], "conflicts": []}
        end = datetime.fromtimestamp(end_ms / 1000, timezone.utc)
        async with db.pool.acquire() as connection:
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                incomes = [dict(row) for row in await connection.fetch(_INCOME_SQL, account_id, start, end)]
                symbols = sorted({str(row["symbol"]) for row in incomes if row.get("symbol")}
                                 | (preliminary_symbols if requested_end_ms is None else set()))
                baseline_rows = [dict(row) for row in await connection.fetch(
                    _BASELINE_SQL, account_id, symbols, end)]
                baselines = {}
                for row in baseline_rows:
                    baselines.setdefault(str(row["symbol"]), row)
                if not pm:
                    classic_start = await connection.fetchval(
                        "SELECT observed_at FROM trading.account_mode_equity WHERE account_id=$1 AND cutover_ms=$2 "
                        "AND observation='classic_open'", account_id, cutover)
                    if classic_start is None:
                        raise ValueError("缺少经典账户期初空仓证据")
                    for symbol in symbols:
                        if classic_start < end and (symbol not in baselines or baselines[symbol]["flat_at"] < classic_start):
                            baselines[symbol] = dict(account_id=account_id, symbol=symbol, flat_at=classic_start, exchange_qty=0)
                earliest = min([start] + [row["flat_at"] for row in baselines.values()])
                trade_ids = sorted({int(row["trade_id"]) for row in incomes if row.get("trade_id") is not None})
                fills = [dict(row) for row in await connection.fetch(
                    _FILL_SQL, account_id, symbols, earliest, end, trade_ids)]
                # Patch B-4：trades 按窗口内 fills 的 order_id 集合收敛（同一 order_id 全量行返回）。
                fill_order_ids = sorted({str(row["order_id"]) for row in fills if row.get("order_id") is not None})
                trades = [dict(row) for row in await connection.fetch(_TRADE_SQL, account_id, fill_order_ids)]
                cutover = account_cutover_ms(account_id)
                conditions = [dict(row) for row in await connection.fetch(_CONDITION_SQL, account_id, symbols, cutover)]
                if cutover is not None:
                    conditions.extend(dict(row) for row in await connection.fetch(_CLASSIC_CONDITIONS, account_id, symbols, cutover))
                manual = [dict(row) for row in await connection.fetch(_MANUAL_SQL, account_id, start, end)]
                existing = [dict(row) for row in await connection.fetch(_EXISTING_SQL, account_id, start, end)]
                earliest_ms = int(earliest.timestamp() * 1000)
                cursors = [dict(row) for row in await connection.fetch(
                    _CURSOR_SQL, account_id, earliest_ms, end_ms)]
        links = []
        if symbols:
            if client is None:
                client, code = _build_client_from_env()
                if client is None:
                    raise RuntimeError(f"账户签名客户端不可用: {code}")
            links = await _fetch_links(client, symbols, earliest_ms, end_ms)
            links = [{**row, "account_id": account_id} for row in links]
        gaps = sorted({gap for left, right, active in observed_symbol_windows(account_id, start_ms, end_ms, incomes, fills)
                       for gap in coverage_gaps(cursors, account_id, left, right, active)})
        position_qty, position_proofs, position_rejections, new_baselines = {}, {}, {}, []
        if client is not None:
            for symbol in symbols:
                qty, reason, proof = await verified_position_at_cutoff(client, symbol, end_ms)
                if reason:
                    position_rejections[symbol] = reason
                    continue
                position_qty[symbol] = qty
                position_proofs[symbol] = proof
                if qty == 0 and symbol not in baselines and not gaps:
                    new_baselines.append({"account_id": account_id, "symbol": symbol,
                                          "flat_at": end, "exchange_qty": Decimal(0),
                                          "evidence": proof})
        replay_baselines = {symbol: row for symbol, row in baselines.items()
                            if symbol in position_qty and row["flat_at"] < end}
        fill_coverage = {
            symbol: "fills:" + symbol not in coverage_gaps(
                cursors, account_id,
                int(baseline["flat_at"].timestamp() * 1000), end_ms, {symbol})
            for symbol, baseline in replay_baselines.items()
        }
        replay = build_replay_by_symbol(account_id, replay_baselines, fills,
                                        trades, links, conditions, position_qty,
                                        end, fill_coverage)
        plan = plan_reconciliation(incomes, fills, trades, links, conditions,
                                   manual, existing, replay)
        async with db.pool.acquire() as connection:
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                historical, pending = await historical_funding(connection, account_id, end)
        known = {_key(r): r for r in plan["derived_rows"]}
        resolved = set(known) | {_key(row) for row in historical + manual + existing}
        for event in incomes:
            symbol = event["symbol"]
            if (event["income_type"] not in FUNDING_TYPES or _key(event) in resolved
                    or not position_qty.get(symbol) or symbol in replay_baselines):
                continue
            scoped = [f for f in fills if f["symbol"] == symbol]
            _, owners = _order_map(account_id, symbol, scoped, trades, links, conditions)
            row, _ = recover_from_checkpoint(event, end, position_qty[symbol],
                                             position_proofs[symbol], scoped, owners, cursors)
            if row:
                historical.append(row)
                resolved.add(_key(row))
        recovered_ids = {_key(row) for row in historical}
        pending = [r for r in pending if (account_id, r["income_type"], r["tran_id"]) not in recovered_ids]
        for row in historical:
            previous = known.get(_key(row))
            if previous is None:
                plan["derived_rows"].append(row)
            elif previous["strategy"] != row["strategy"]:
                plan["conflicts"].append({"tran_id": str(row["tran_id"]), "reason": "replay_owner_conflict"})
        solved = {_key(row) for row in historical}
        plan["rejected"] = [r for r in plan["rejected"] if not (
            r["income_type"] in FUNDING_TYPES and _key(r) in solved)]
        plan["baseline_rows"] = new_baselines
        result = {**window, "account_id": account_id, "month": month,
                  "start_ms": start_ms, "end_ms": end_ms,
                  "coverage_gaps": gaps, "algo_links_observed": len(links),
                  "orders_proven": len(plan["order_rows"]),
                  "candidates": [{"account_id": row["account_id"],
                                   "income_type": row["income_type"],
                                   "tran_id": str(row["tran_id"]),
                                   "symbol": row["symbol"],
                                   "strategy": row["strategy"],
                                   "method": row["method"],
                                   "income": str(row["income"])}
                                  for row in plan["derived_rows"]],
                  "historical_pending": pending, "position_rejections": position_rejections,
                  "new_flat_baselines": len(new_baselines),
                  "income_candidates": len(plan["derived_rows"]),
                  "rejected": plan["rejected"], "conflicts": plan["conflicts"],
                  "examined": plan["examined"], "mode": "shadow"}
        if apply:
            async with db.pool.acquire() as connection:
                result["write_result"] = await apply_plan(connection, plan, coverage_complete=not gaps)
            result["mode"] = "apply"
        return result
    finally:
        if client is not None:
            await client.close()
        await db.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Exchange income owner shadow reconciliation")
    period = parser.add_mutually_exclusive_group(required=True)
    period.add_argument("--month")
    period.add_argument("--current-month", action="store_true")
    parser.add_argument("--account-id", default=os.environ.get("TRADE_ACCOUNT_ID", "default"))
    parser.add_argument("--apply", action="store_true", help="insert only after full coverage and zero conflicts")
    parser.add_argument("--end-ms", type=int, help="exclusive fact watermark, no later than now minus one second")
    args = parser.parse_args()
    try:
        month = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m") if args.current_month else args.month
        with redirect_stdout(sys.stderr):
            result = asyncio.run(_run(month, args.account_id, args.apply,
                                      args.end_ms))
        print(json.dumps(result,
                         ensure_ascii=False, sort_keys=True, indent=2, default=str))
    except (RuntimeError, ValueError) as exc:
        parser.exit(1, f"reconciliation failed: {exc}\n")


if __name__ == "__main__":
    main()
