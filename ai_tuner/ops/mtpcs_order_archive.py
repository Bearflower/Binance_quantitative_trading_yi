"""Archive signed MTPCS entry order identities in PostgreSQL, including unfilled orders."""

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid

from shared import egress_budget

# 12b(b)：归档脚本对本地出站预算让路的有界等待默认值（秒），可用环境变量覆盖。
DEFAULT_ARCHIVE_BUDGET_WAIT_SECONDS = 70
_BUDGET_RETRY_SLEEP_SECONDS = 1.0


async def _with_budget_retry(call_factory, deadline):
    """对只读请求做 egress_budget.Deferred 有界重试（本脚本自包含，避免跨脚本导入）。"""
    while True:
        try:
            return await call_factory()
        except egress_budget.Deferred:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_BUDGET_RETRY_SLEEP_SECONDS)


def _budget_wait_deadline():
    """整体有界截止时间：默认 70 秒，可用 MTPCS_ARCHIVE_BUDGET_WAIT_SECONDS 覆盖。"""
    try:
        wait = float(os.environ.get("MTPCS_ARCHIVE_BUDGET_WAIT_SECONDS",
                                    DEFAULT_ARCHIVE_BUDGET_WAIT_SECONDS))
    except (TypeError, ValueError):
        wait = DEFAULT_ARCHIVE_BUDGET_WAIT_SECONDS
    if wait < 0:
        wait = DEFAULT_ARCHIVE_BUDGET_WAIT_SECONDS
    return time.monotonic() + wait

START_BY_STRATEGY = {
    "btc_eth": 1795416151701,  # 2026-11-23 06:42:31.701 UTC
    "btc_eth_aggressive": 1795416173036,
}
START_MS = min(START_BY_STRATEGY.values())
ACCOUNT = "default"
SYMBOLS = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT")
PAGE_LIMIT = 1000
DAY_MS = 24 * 60 * 60 * 1000
# 12b(b) 追补加速：history 窗口由 1 天扩到 6 天（<7 天上限，历史页饱和时
# history_pages 仍会递归二分），单次运行最多向前扫描 14 天（可用环境变量覆盖），
# 使长期落后游标（2026-11-25 起）可在有限个日周期内追平而不增加单次预算压力。
SCAN_WINDOW_MS = 6 * DAY_MS
DEFAULT_MAX_SCAN_DAYS = 14
OVERLAP_MS = 15 * 60 * 1000
SETTLE_MS = 2 * 60 * 1000
ORIGINAL_CLIENT_ID = re.compile(r"mt1([tr])[0-9a-f]{32}")

# The aggressive strategy's ID does not encode the branch. Keep the exact
# reservation join available even if the operational reservation is retired.
_AGGRESSIVE_INTENTS = """
SELECT symbol,client_order_id,geometry->'signal'->>'entry_intent' AS intent
FROM trading.entry_risk_reservation
WHERE account_id=$1 AND strategy_id='btc_eth_aggressive'
  AND geometry->'signal'->>'entry_intent' IN ('trend','mean_reversion')
UNION
SELECT payload->>'symbol',payload->>'client_order_id',payload->'geometry'->'signal'->>'entry_intent'
FROM trading.entry_activity_source_fact
WHERE account_id=$1 AND kind='intent' AND payload->>'strategy_id'='btc_eth_aggressive'
  AND payload->'geometry'->'signal'->>'entry_intent' IN ('trend','mean_reversion')
"""

_HAS_ORDER = """
SELECT EXISTS (
    SELECT 1 FROM trading.entry_order_observation
    WHERE account_id=$1 AND symbol=$2 AND order_id=$3 AND client_order_id=$4
      AND outcome='ok' AND source=$5
      AND raw_payload->>'reduceOnly'='false'
      AND coalesce(raw_payload->>'closePosition','false')='false'
)
"""


def identity(row):
    order_id = str(row["orderId"])
    if not re.fullmatch(r"[1-9][0-9]*", order_id) or not isinstance(row["clientOrderId"], str):
        raise ValueError("invalid order identity")
    return row["symbol"], order_id, row["clientOrderId"]


async def history_pages(venue, symbol, start, end, *, deadline):
    pending = [(start, end)]
    while pending:
        left, right = pending.pop()
        # 12b(b)：对共享出站预算让路做有界重试；其他异常不吞、直接上抛。
        # deadline 由 scan 入口统一建立并贯穿，保证整体等待有界（默认 70 秒）。
        rows = await _with_budget_retry(
            lambda: venue.history(symbol, left, right - 1),
            deadline,
        )
        if not isinstance(rows, list):
            raise ValueError("missing signed order history")
        if len(rows) < PAGE_LIMIT:
            yield left, right, rows
            continue
        if right - left <= 1:
            raise ValueError("signed order history is saturated at one millisecond")
        middle = (left + right) // 2
        pending.extend(((middle, right), (left, middle)))


async def scan(store, venue, start, end, *, persist, deadline=None):
    """Read [start, end) in bounded pages. Failed reads leave the caller's cursor in place."""
    # 12b(b)：整体有界截止时间在入口统一建立，贯穿 history_pages 与 get_order_by_client_id，
    # 避免每页/每单各自新建窗口导致整体等待无界膨胀。
    if deadline is None:
        deadline = _budget_wait_deadline()
    counts = dict.fromkeys(START_BY_STRATEGY, 0)
    result = dict(matched=counts, written=0, persisted=0, covered_until_ms=end)
    intents = await store.intents()
    seen = set()
    for window_start in range(start, end, SCAN_WINDOW_MS):
        window_end = min(end, window_start + SCAN_WINDOW_MS)
        for symbol in SYMBOLS:
            async for left, right, rows in history_pages(
                    venue, symbol, window_start, window_end, deadline=deadline):
                for candidate in rows:
                    key = identity(candidate)
                    at = candidate["time"]
                    if key[0] != symbol or type(at) is not int or not left <= at < right:
                        raise ValueError("unexpected signed order history identity or time")
                    _, _, client_id = key
                    if ORIGINAL_CLIENT_ID.fullmatch(client_id):
                        strategy = "btc_eth"
                        if (symbol, client_id) in intents:
                            raise ValueError("client identity matches both MTPCS versions")
                    elif (symbol, client_id) in intents:
                        strategy = "btc_eth_aggressive"
                    else:
                        continue
                    if at < START_BY_STRATEGY[strategy] or candidate.get("reduceOnly") in (True, "true"):
                        continue
                    if candidate.get("reduceOnly") not in (False, "false") or candidate.get(
                            "closePosition", False) not in (False, "false"):
                        raise ValueError("signed entry order role is unverified")
                    if key in seen:
                        continue
                    seen.add(key)
                    counts[strategy] += 1
                    if await store.contains(candidate):
                        result["persisted"] += 1
                        continue
                    # 12b(b)：get_order_by_client_id 同样对共享出站预算让路做有界重试。
                    signed = await _with_budget_retry(
                        lambda: venue.get_order_by_client_id(symbol, client_id),
                        deadline,
                    )
                    if (not isinstance(signed, dict) or identity(signed) != key or signed["time"] != at
                            or signed.get("reduceOnly") not in (False, "false")
                            or signed.get("closePosition", False) not in (False, "false")):
                        raise ValueError("signed entry lookup identity or order role differs")
                    if persist:
                        result["written"] += int(await store.append(signed))
                        result["persisted"] += 1
    return result


class PostgresOrderArchive:
    def __init__(self, db, protocol, credential_fingerprint, source):
        self.db = db
        self.protocol = protocol
        self.fingerprint = credential_fingerprint
        self.source = source
        self.batch = str(uuid.uuid4())

    async def intents(self):
        intents = {}
        for row in await self.db.fetch(_AGGRESSIVE_INTENTS, ACCOUNT):
            key = row["symbol"], row["client_order_id"]
            if key in intents and intents[key] != row["intent"]:
                raise ValueError("conflicting aggressive opening intent")
            intents[key] = row["intent"]
        return intents

    async def contains(self, row):
        return await self.db.fetchval(_HAS_ORDER, ACCOUNT, *identity(row), self.source)

    async def append(self, row):
        p = self.protocol
        raw = {key: value for key, value in row.items() if key in p._ORDER_FIELDS}
        symbol, order_id, client_id = identity(raw)
        original_qty, executed_qty = p._number(raw["origQty"]), p._number(raw["executedQty"])
        digest = p._digest(raw)
        p._valid_order(dict(
            account_id=ACCOUNT, client_order_id=client_id, order_id=order_id,
            symbol=symbol, side=raw["side"], status=raw["status"],
            orig_qty=original_qty, executed_qty=executed_qty, raw_payload=raw,
            payload_sha256=digest, credential_fingerprint=self.fingerprint, source=self.source,
            outcome="ok", observed_at=datetime.now(timezone.utc),
        ))
        async with self.db.transaction():
            # Use the identity lock already enforced by the observation trigger.
            await self.db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"entry-client:{ACCOUNT}:{client_id}",
            )
            if await self.contains(row):
                return False
            await self.db.execute(
                p._INSERT_ORDER, ACCOUNT, client_id, symbol, order_id, raw["side"], raw["status"],
                original_qty, executed_qty, "ok", p._json(raw), digest, self.fingerprint, self.source, self.batch,
            )
        return True


async def main(cursor, persist, expected_mode):
    import asyncpg
    import structlog

    from ai_tuner.allocation import activity_evidence
    from shared.accounting.account_cutover import account_cutover_ms, collection_window
    from shared.binance_account_mode import configured_pm
    from shared.readonly_client import ReadOnlyBinanceClient

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    if os.getenv("TRADE_ACCOUNT_ID", ACCOUNT) != ACCOUNT:
        raise ValueError("MTPCS 账户标识不一致")

    class ReadOnlyOrders(ReadOnlyBinanceClient):
        async def history(self, symbol, start, end):
            # The general history wrapper converts a non-list response to an empty
            # page. The archive must distinguish an empty page from a failed read.
            return await self._request("GET", "/fapi/v1/allOrders", {
                "symbol": symbol, "startTime": start, "endTime": end, "limit": PAGE_LIMIT,
            }, signed=True)

    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    pm = configured_pm()
    if expected_mode != ('pm' if pm else 'classic'):
        raise ValueError("归档游标与交易所账户模式不符")
    first, last = collection_window(START_MS, now - SETTLE_MS - 1, pm, account_cutover_ms(ACCOUNT))
    eligible_end = last + 1
    cursor = first if cursor is None else cursor
    if not first <= cursor <= now or cursor > eligible_end:
        raise ValueError("invalid MTPCS order archive cursor")
    try:
        max_scan_days = int(os.environ.get("MTPCS_ARCHIVE_MAX_SCAN_DAYS", DEFAULT_MAX_SCAN_DAYS))
    except (TypeError, ValueError):
        max_scan_days = DEFAULT_MAX_SCAN_DAYS
    if max_scan_days <= 0:
        max_scan_days = DEFAULT_MAX_SCAN_DAYS
    end = min(eligible_end, cursor + max_scan_days * DAY_MS)
    start = max(first, cursor - OVERLAP_MS)
    db = await asyncpg.connect(
        host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"], command_timeout=10,
    )
    api = ReadOnlyOrders(os.environ["BINANCE_API_KEY"], os.environ["BINANCE_API_SECRET"],
                         use_unified_account=pm, testnet=False, instance_id="mtpcs-order-archive")
    store = PostgresOrderArchive(db, activity_evidence, hashlib.sha256(api._api_key.encode()).hexdigest(),
                                 activity_evidence.SOURCE if pm else activity_evidence.CLASSIC_SOURCE)
    try:
        if persist:
            result = await scan(store, api, start, end, persist=True)
        else:
            async with db.transaction(readonly=True):
                result = await scan(store, api, start, end, persist=False)
        return dict(result, account_mode=expected_mode, up_to_date=end >= eligible_end)
    finally:
        await api.close()
        await db.close()


if __name__ == "__main__":
    start = int(sys.argv[1]) if sys.argv[1] else None
    print(json.dumps(asyncio.run(main(start, sys.argv[2] == "persist", sys.argv[3]))))
