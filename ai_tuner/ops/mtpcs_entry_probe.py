"""Production container stdin probe. Uses only signed GETs and read-only SELECTs."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
import re
import sys
import time

import asyncpg
import structlog

from shared.accounting.account_cutover import account_cutover_ms, collection_window
from shared.binance_account_mode import configured_pm
from shared import egress_budget
from shared.readonly_client import ReadOnlyBinanceClient

UTC = timezone.utc
START_BY_STRATEGY = {
    "btc_eth": datetime(2026, 11, 23, 6, 42, 31, 700917, tzinfo=UTC),
    "btc_eth_aggressive": datetime(2026, 11, 23, 6, 42, 53, 35033, tzinfo=UTC),
}
START = min(START_BY_STRATEGY.values())
ACCOUNT = "default"
SYMBOLS = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT")
STRATEGIES = ("btc_eth", "btc_eth_aggressive")

# 12b(a)：逐日 1 天窗口改为 6 天窗口，降低请求次数；窗口被截断时递归二分。
SCAN_WINDOW_DAYS = 6
# 12b(a)：共享出站预算让路的有界等待默认值（秒），可用环境变量覆盖。
DEFAULT_BUDGET_WAIT_SECONDS = 70
# 12b(a)：捕获 Deferred 后短暂休眠再重试的间隔（秒）。
_BUDGET_RETRY_SLEEP_SECONDS = 1.0


def _budget_wait_deadline():
    """整体有界截止时间：脚本启动后默认 70 秒，可用 MTPCS_PROBE_BUDGET_WAIT_SECONDS 覆盖。"""
    try:
        wait = float(os.environ.get("MTPCS_PROBE_BUDGET_WAIT_SECONDS", DEFAULT_BUDGET_WAIT_SECONDS))
    except (TypeError, ValueError):
        wait = DEFAULT_BUDGET_WAIT_SECONDS
    if wait < 0:
        wait = DEFAULT_BUDGET_WAIT_SECONDS
    return time.monotonic() + wait


async def _with_budget_retry(call_factory, deadline):
    """对只读请求做 egress_budget.Deferred 有界重试。

    捕获 Deferred 后短暂 sleep（默认 1 秒）重试，直到 deadline 超时；超时后重新抛出
    Deferred。其他异常不吞，直接向上抛，避免掩盖真实故障。
    """
    while True:
        try:
            return await call_factory()
        except egress_budget.Deferred:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_BUDGET_RETRY_SLEEP_SECONDS)


async def _scan_symbol_range(api, symbol, range_start, range_end, *,
                              found, reservations, recorded_owners, deadline):
    """扫描单个 symbol 的一个时间范围；返回被截断（>=1000）时递归二分窗口继续扫描。

    保持与原 inspect_first 完全一致的 order 处理与验证规则（识别策略/intent、
    get_user_trades 核验、matching 非空且 <1000 等），仅：
    - 对 API 调用做 egress_budget.Deferred 有界重试（对本地预算让路）；
    - 返回 >=1000 时递归二分窗口继续扫描，窗口缩到 1ms 仍 >=1000 才抛 RuntimeError。
    """
    orders = await _with_budget_retry(
        lambda: api.get_order_history(
            symbol,
            int(range_start.timestamp() * 1000),
            int(range_end.timestamp() * 1000),
            limit=1000,
        ),
        deadline,
    )
    if len(orders) >= 1000:
        # 窗口被截断：递归二分，窗口缩到 1ms 仍 >=1000 才认定历史真被截断。
        if range_end - range_start <= timedelta(milliseconds=1):
            raise RuntimeError(f"history may be truncated for {symbol} in {range_start}")
        mid = range_start + (range_end - range_start) / 2
        await _scan_symbol_range(
            api, symbol, range_start, mid,
            found=found, reservations=reservations,
            recorded_owners=recorded_owners, deadline=deadline,
        )
        await _scan_symbol_range(
            api, symbol, mid + timedelta(milliseconds=1), range_end,
            found=found, reservations=reservations,
            recorded_owners=recorded_owners, deadline=deadline,
        )
        return
    for order in orders:
        cid = order["clientOrderId"]
        order_id = str(order["orderId"])
        if order.get("reduceOnly") in (True, "true") or Decimal(order["executedQty"]) <= 0:
            continue
        if re.fullmatch(r"mt1[tr][a-f0-9]{32}", cid):
            strategy = STRATEGIES[0]
            intent = "trend" if cid[3] == "t" else "mean_reversion"
        elif (symbol, cid) in reservations:
            strategy = STRATEGIES[1]
            intent = reservations[symbol, cid].get("entry_intent")
        elif len(owners := recorded_owners.get((symbol, order_id), set())) == 1:
            strategy = next(iter(owners))
            intent = None
        else:
            continue
        if int(order["time"]) < int(START_BY_STRATEGY[strategy].timestamp() * 1000):
            continue
        trades = await _with_budget_retry(
            lambda: api.get_user_trades(symbol, order_id=order_id, limit=1000),
            deadline,
        )
        matching = [r for r in trades if str(r["orderId"]) == order_id and r["symbol"] == symbol]
        if not matching or len(matching) >= 1000:
            raise RuntimeError(f"missing or truncated signed fills for {symbol} order {order_id}")
        found.append((strategy, symbol, order_id, cid, intent, order, matching))


async def inspect_first(db, api, resume_after=None):
    now = datetime.now(UTC)
    first, last = collection_window(int(START.timestamp() * 1000), int(now.timestamp() * 1000),
                                    api.use_unified_account, account_cutover_ms(ACCOUNT))
    start = datetime.fromtimestamp(first / 1000, UTC)
    until = datetime.fromtimestamp(last / 1000, UTC)
    scan_start = start
    if resume_after is not None:
        candidate = resume_after if resume_after.tzinfo else resume_after.replace(tzinfo=UTC)
        candidate = candidate.astimezone(UTC)
        if start < candidate <= until:
            scan_start = candidate
    reservations = {}
    recorded_owners = {}
    async with db.transaction(readonly=True):
        for row in await db.fetch(
                "SELECT client_order_id,symbol,geometry FROM trading.entry_risk_reservation "
                "WHERE account_id=$1 AND strategy_id=$2 AND created_at >= $3",
                ACCOUNT, STRATEGIES[1], start):
            geometry = row["geometry"]
            if isinstance(geometry, str):
                geometry = json.loads(geometry)
            reservations[(row["symbol"], row["client_order_id"])] = geometry.get("signal", {})

        cutoff_beijing = (start + timedelta(hours=8)).replace(tzinfo=None)
        owners = await db.fetch(
            "SELECT symbol,order_id::text AS order_id,strategy FROM trading.order_strategy_evidence "
            "WHERE account_id=$1 AND observed_at >= $2 AND strategy=ANY($3::text[]) UNION "
            "SELECT symbol,order_id::text AS order_id,strategy FROM trading.trade_records "
            "WHERE account_id=$1 AND executed_at >= $4 AND strategy=ANY($3::text[]) AND order_id IS NOT NULL",
            ACCOUNT, start, list(STRATEGIES), cutoff_beijing,
        )
        for row in owners:
            recorded_owners.setdefault((row["symbol"], row["order_id"]), set()).add(row["strategy"])

    result = {strategy: None for strategy in STRATEGIES}
    oldest = scan_start
    found = []
    # 12b(a)：逐日 1 天窗口改为 6 天窗口，降低请求次数；窗口被截断（>=1000）时递归二分，
    # 对 get_order_history / get_user_trades 做 egress_budget.Deferred 有界重试（对本地预算让路）。
    deadline = _budget_wait_deadline()
    while oldest <= until and {p[0] for p in found} != set(STRATEGIES):
        newest = min(until, oldest + timedelta(days=SCAN_WINDOW_DAYS))
        for symbol in SYMBOLS:
            await _scan_symbol_range(
                api, symbol, oldest, newest,
                found=found, reservations=reservations,
                recorded_owners=recorded_owners, deadline=deadline,
            )
        oldest = newest + timedelta(milliseconds=1)

    for strategy, symbol, order_id, cid, intent, order, trades in sorted(
            found, key=lambda row: min(int(t["time"]) for t in row[-1])):
        if result[strategy] is not None:
            continue
        keys = [str(trade["id"]) for trade in trades]
        async with db.transaction(readonly=True):
            signals = await db.fetch(
                f"SELECT id,status,direction,metadata->>'entry_intent' AS entry_intent,"
                f"metadata->>'entry_order_id' AS order_id,metadata->>'entry_client_order_id' AS client_id "
                f"FROM {strategy}.trade_signals WHERE symbol=$1 AND "
                "(metadata->>'entry_order_id'=$2 OR metadata->>'entry_client_order_id'=$3) ORDER BY id",
                symbol, order_id, cid,
            )
            owners = await db.fetch(
                "SELECT DISTINCT strategy,source_kind FROM trading.order_strategy_evidence "
                "WHERE account_id=$1 AND symbol=$2 AND order_id::text=$3 UNION "
                "SELECT DISTINCT strategy,'trade_records' AS source_kind FROM trading.trade_records "
                "WHERE account_id=$1 AND symbol=$2 AND order_id=$3",
                ACCOUNT, symbol, order_id,
            )
            fill_ids = await db.fetch(
                "SELECT trade_id::text FROM trading.execution_fact_fill "
                "WHERE account_id=$1 AND symbol=$2 AND order_id::text=$3", ACCOUNT, symbol, order_id,
            )
        observed = {row["trade_id"] for row in fill_ids}
        owner_values = {row["strategy"] for row in owners}
        side = "LONG" if order["side"] == "BUY" else "SHORT"
        signal_matches = len(signals) == 1 and all(
            signals[0][key] == exp for key, exp in
            (("entry_intent", intent), ("direction", side), ("order_id", order_id), ("client_id", cid))
        )
        signed_qty = sum(Decimal(trade["qty"]) for trade in trades)
        quantity_matches = signed_qty == Decimal(order["executedQty"])
        checks = {
            "intent": intent in {"trend", "mean_reversion"},
            "signal_matches_order": signal_matches,
            "signed_fill_quantity_matches": quantity_matches,
            "fact_ledger_has_all_signed_fills": set(keys) == observed,
            "exclusive_owner": owner_values == {strategy},
        }
        result[strategy] = {
            "state": "verified" if all(checks.values()) else "needs_evidence",
            "filled_at_utc": datetime.fromtimestamp(min(int(t["time"]) for t in trades) / 1000, UTC),
            "symbol": symbol, "direction": side, "intent": intent, "order_id": order_id,
            "client_order_id": cid, "signed_fill_count": len(keys), "filled_qty": str(signed_qty),
            "order_status": order["status"], "signals": [dict(row) for row in signals],
            "owners": [dict(row) for row in owners], "checks": checks,
        }
    return {"checked_at_utc": now, "start": start, "scan_start": scan_start,
            "covered_until_utc": until, "strategies": result}


async def main():
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    pm = configured_pm()
    if (os.getenv("TRADE_ACCOUNT_ID", ACCOUNT) != ACCOUNT or len(sys.argv) not in (2, 3)
            or sys.argv[1] != ('pm' if pm else 'classic')):
        raise RuntimeError("account mismatch")
    resume_after = None
    if len(sys.argv) == 3:
        resume_after = datetime.fromisoformat(sys.argv[2])
    db = await asyncpg.connect(host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]),
                               database=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                               password=os.environ["DB_PASSWORD"])
    api = ReadOnlyBinanceClient(os.environ["BINANCE_API_KEY"], os.environ["BINANCE_API_SECRET"],
                                use_unified_account=pm, instance_id="mtpcs-entry-probe")
    try:
        print(json.dumps(await inspect_first(db, api, resume_after), default=str, ensure_ascii=False))
    finally:
        await api.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
