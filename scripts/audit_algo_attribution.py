"""Read-only evidence manifest for PM algo-triggered income attribution.

This command never writes a strategy owner. A candidate still requires review
before it can enter the published exchange ledger.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
import sys
import time

from shared.accounting.account_cutover import classic_cutover_ms, order_epoch
from scripts.export_execution_facts import _build_client_from_env
from scripts.report_economic_ledger import month_window_ms


MAX_ALGO_WINDOW_MS = 6 * 24 * 60 * 60 * 1000
_EVENT_SQL = (
    "SELECT i.account_id, i.symbol, i.trade_id, i.tran_id, i.income_type, "
    "i.income, i.asset, i.event_time_utc, f.order_id, f.trade_time_utc, f.realized_pnl, "
    "f.commission, f.commission_asset, f.side AS fill_side FROM trading.execution_fact_income i "
    "JOIN trading.execution_fact_fill f ON f.account_id=i.account_id "
    "AND f.symbol=i.symbol AND f.trade_id=i.trade_id "
    "WHERE i.account_id=$1 AND i.event_time_utc >= $2 AND i.event_time_utc < $3 "
    "AND i.income_type IN ('REALIZED_PNL','COMMISSION') AND i.asset='USDT'"
)
_CONDITION_SQL = (
    "SELECT symbol, algo_id, strategy_name FROM btc_eth.condition_orders "
    "WHERE algo_id IS NOT NULL AND symbol=ANY($1::text[]) AND account_id=$2 "
    "AND ($3::bigint IS NULL OR created_at < to_timestamp($3::double precision / 1000)::timestamp)"
)
_CLASSIC_CONDITIONS = (
    "SELECT account_id,symbol,algo_id,strategy AS strategy_name,side,'classic' AS account_mode "
    "FROM trading.trade_records WHERE account_id=$1 AND symbol=ANY($2::text[]) "
    "AND order_type='CONDITIONAL_ORDER' AND algo_id IS NOT NULL "
    "AND executed_at >= timezone('Asia/Shanghai',to_timestamp($3::bigint/1000.0))"
)
_OWNER_SQL = (
    "SELECT symbol, order_id, strategy, executed_at FROM trading.trade_records "
    "WHERE account_id=$1 AND symbol=ANY($2::text[]) AND order_id IS NOT NULL"
)


def assemble_candidates(events, links, condition_owners, existing_owners, cutover=None):
    """Require a unique exchange algo link, unique local strategy and exact amount."""
    by_order = defaultdict(dict)
    for link in links:
        key = (str(link["symbol"]), str(link["actual_order_id"]), link.get("account_mode", "pm"))
        by_order[key][str(link["algo_id"])] = link
    by_algo = defaultdict(set)
    for row in condition_owners:
        mode = row.get("account_mode", "pm")
        side = row.get("side") if mode == "classic" else None
        if mode == "classic" and side not in ("BUY", "SELL"):
            continue
        by_algo[(str(row["symbol"]), str(row["algo_id"]), mode, side)].add(str(row["strategy_name"]))
    existing = defaultdict(set)
    for row in existing_owners:
        existing[(str(row["symbol"]), str(row["order_id"]), order_epoch(row.get("executed_at"), cutover))].add(str(row["strategy"]))

    candidates, rejected = [], []
    for row in events:
        symbol, order_id = str(row["symbol"]), str(row["order_id"])
        identity = {"account_id": str(row["account_id"]), "symbol": symbol,
                    "income_type": str(row["income_type"]), "tran_id": str(row["tran_id"])}
        epoch = order_epoch(row.get("trade_time_utc", row["event_time_utc"]), cutover)
        order_key = (symbol, order_id, epoch)
        linked = by_order.get(order_key, {})
        if epoch != order_epoch(row["event_time_utc"], cutover):
            reason = "fill_mode_mismatch"
        elif len(linked) > 1:
            reason = "ambiguous_algo_link"
        elif not linked:
            reason = "already_owned" if existing.get(order_key) else "no_algo_link"
        else:
            algo_id, link = next(iter(linked.items()))
            side = link.get("side") if epoch == "classic" else None
            strategies = by_algo.get((symbol, algo_id, epoch, side), set())
            if epoch == "classic" and side != row.get("fill_side"):
                reason = "algo_fill_side_mismatch"
            elif len(strategies) != 1:
                reason = "missing_or_ambiguous_strategy"
            elif existing.get(order_key) and existing[order_key] != strategies:
                reason = "existing_owner_conflict"
            elif existing.get(order_key):
                reason = "already_owned"
            elif row["income_type"] == "COMMISSION" and row["commission_asset"] != "USDT":
                reason = "non_usdt_fill_commission"
            else:
                expected = (Decimal(str(row["realized_pnl"]))
                            if row["income_type"] == "REALIZED_PNL"
                            else -Decimal(str(row["commission"])))
                reason = None if Decimal(str(row["income"])) == expected else "income_fill_mismatch"
        if reason:
            rejected.append(dict(identity, reason=reason))
            continue
        candidates.append(dict(identity, trade_id=str(row["trade_id"]),
                               order_id=order_id, algo_id=algo_id,
                               strategy=next(iter(strategies)),
                               income=str(row["income"]),
                               asset=str(row["asset"]),
                               event_time_utc=row["event_time_utc"].isoformat(),
                               algo_payload_sha256=link["payload_sha256"],
                               algo_status=link.get("algo_status"),
                               algo_create_time_ms=link.get("create_time_ms"),
                               algo_trigger_time_ms=link.get("trigger_time_ms")))
    sort_key = lambda item: (item["symbol"], item["income_type"], item["tran_id"])
    return {"candidates": sorted(candidates, key=sort_key),
            "rejected": sorted(rejected, key=sort_key)}


async def _fetch_links(client, symbols, start_ms, end_ms, window_indexes=None, on_window=None):
    """抓取 (symbol, 6天窗口) 的 algo 链接行。

    ``window_indexes`` 为可选的窗口索引集合（相对 start_ms 的
    ``floor((left-start_ms)/MAX_ALGO_WINDOW_MS)``）。为 ``None`` 时保持历史行为：
    对每个 symbol 抓取 [start_ms, end_ms) 内全部窗口。调用方已知只有部分窗口
    含成交时传入该集合，可显著减少签名 GET 次数；传入空集合等价于无窗口可抓。

    ``on_window`` 为可选回调 ``on_window(symbol, index, left, right, window_links)``，
    在每个「实际发出签名 GET」的窗口抓取并处理完后调用一次（sync）。left/right 为
    该窗口的毫秒边界；window_links 为该窗口已过滤 actualOrderId 无效行的链接行列表。
    供调用方做窗口粒度冻结缓存。不在 window_indexes 内、或被调用方自行缓存命中的
    窗口，不触发本回调。
    """
    pm = getattr(client, "use_unified_account", True) is not False
    cutover = classic_cutover_ms()
    if not pm and cutover is None:
        raise ValueError("经典账户条件单核对需要切点")
    if cutover is not None:
        if pm:
            end_ms = min(end_ms, cutover)
        else:
            start_ms = max(start_ms, cutover)
    endpoint = "/papi/v1/um/algo/allAlgoOrders" if pm else "/fapi/v1/allAlgoOrders"
    links = []
    for symbol in symbols:
        left = start_ms
        while left < end_ms:
            right = min(left + MAX_ALGO_WINDOW_MS, end_ms)
            index = (left - start_ms) // MAX_ALGO_WINDOW_MS
            if window_indexes is not None and index not in window_indexes:
                left = right
                continue
            rows = await client._request("GET", endpoint, {
                "symbol": symbol, "startTime": left, "endTime": right - 1,
                "limit": 1000,
            }, signed=True)
            if not isinstance(rows, list) or len(rows) >= 1000:
                raise RuntimeError(f"条件单历史未证实完整: {symbol} {left}-{right}")
            window_links = []
            for row in rows:
                if str(row.get("symbol")) != symbol:
                    raise RuntimeError(f"条件单币种不符: {symbol}")
                actual = row.get("actualOrderId")
                if actual in (None, "", "0", 0):
                    continue
                algo_id, order_id = int(row["algoId"]), int(actual)
                if algo_id <= 0 or order_id <= 0:
                    raise RuntimeError(f"条件单标识无效: {symbol}")
                if not pm and (int(row.get("createTime") or 0) < cutover or row.get("side") not in ("BUY", "SELL")):
                    raise ValueError("经典条件单缺少切换后创建时间或方向")
                digest = hashlib.sha256(json.dumps(row, sort_keys=True,
                    separators=(",", ":"), default=str).encode()).hexdigest()
                window_links.append({"symbol": symbol, "algo_id": algo_id,
                              "actual_order_id": order_id, "account_mode": "pm" if pm else "classic",
                              "side": row.get("side"),
                              "payload_sha256": digest,
                              "algo_status": row.get("algoStatus"),
                              "create_time_ms": row.get("createTime"),
                              "trigger_time_ms": row.get("triggerTime")})
            links.extend(window_links)
            if on_window is not None:
                # 回调接收窗口边界，供调用方计算缓存键与冻结判定。
                on_window(symbol, index, left, right, window_links)
            left = right
    return links


async def _run(month, account_id):
    from shared.database import DatabaseManager

    if account_id != os.environ.get("TRADE_ACCOUNT_ID", "default") or not account_id.strip():
        raise ValueError("核对账户必须与签名账户配置一致")
    start_ms, end_ms = month_window_ms(month)
    end_ms = min(end_ms, int(time.time() * 1000) - 1000)
    if start_ms >= end_ms:
        raise ValueError("月份尚未开始")
    password = os.environ.get("DATABASE_PASSWORD")
    if not password:
        raise RuntimeError("缺少 DATABASE_PASSWORD")
    db = DatabaseManager(host=os.environ.get("DATABASE_HOST", "localhost"),
                         port=int(os.environ.get("DATABASE_PORT", "5432")),
                         database=os.environ.get("DATABASE_NAME", "trading_platform"),
                         user=os.environ.get("DATABASE_USER", "trading_user"),
                         password=password, min_pool_size=1, max_pool_size=2)
    client = None
    await db.connect()
    try:
        start = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
        end = datetime.fromtimestamp(end_ms / 1000, timezone.utc)
        events = [dict(row) for row in await db.fetch_all(_EVENT_SQL, account_id, start, end)]
        symbols = sorted({str(row["symbol"]) for row in events})
        if not symbols:
            return {"account_id": account_id, "month": month, "candidates": [], "rejected": []}
        conditions = [dict(row) for row in await db.fetch_all(_CONDITION_SQL, symbols, account_id, classic_cutover_ms())]
        existing = [dict(row) for row in await db.fetch_all(_OWNER_SQL, account_id, symbols)]
        client, code = _build_client_from_env()
        if client is None:
            raise RuntimeError(f"币安客户端初始化失败: {code}")
        if not client.use_unified_account:
            conditions = await db.fetch_all(_CLASSIC_CONDITIONS, account_id, symbols, classic_cutover_ms())
        links = await _fetch_links(client, symbols, start_ms, end_ms)
        result = assemble_candidates(events, links, conditions, existing, classic_cutover_ms())
        return {"account_id": account_id, "month": month,
                "start_ms": start_ms, "end_ms": end_ms,
                "algo_links_observed": len(links), "income_events_examined": len(events),
                **result}
    finally:
        if client is not None:
            await client.close()
        await db.disconnect()


def main():
    parser = argparse.ArgumentParser(description="只读核对条件单触发成交与收入；不写入策略归属")
    parser.add_argument("--month", required=True)
    parser.add_argument("--account-id", default=os.environ.get("TRADE_ACCOUNT_ID", "default"))
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args.month, args.account_id)),
                         ensure_ascii=False, sort_keys=True, indent=2))
    except (RuntimeError, ValueError) as exc:
        parser.exit(1, f"条件单归属审计失败: {exc}\n")


if __name__ == "__main__":
    main()
