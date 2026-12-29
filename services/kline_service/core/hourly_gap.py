"""仅在固定标的的小时定时任务中复用同一响应，最多补一根内部缺失行情。"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from shared.utils.logger import get_logger
from .registry import registry
from .table_name_guard import build_kline_table_name

logger = get_logger(__name__)
HOUR = 3600000
SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"})
FIELDS = ("open_time", "open_price", "high_price", "low_price", "close_price", "volume",
          "close_time", "quote_volume", "trade_count", "taker_buy_volume", "taker_buy_quote_volume")


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).replace(tzinfo=None)


def utc_writer(ms):
    # 常规写入仍依赖进程本地时区，时区不一致时不得拼接。
    return datetime.fromtimestamp(ms / 1000) == utc(ms)


def eligible(symbol, interval, minutes):
    from shared.core.config import settings
    return (interval == "1h" and minutes == 120 and symbol in SYMBOLS
            and symbol in (settings.fixed_symbols_list or []))


async def find_gap(db, symbol, current_ms, normal_start):
    end = current_ms // HOUR * HOUR
    if not utc_writer(end):
        raise ValueError("常规写入时区不是 UTC")
    table = build_kline_table_name(symbol, "1h", registry=registry)
    async with db.get_connection() as conn:
        rows = await conn.fetch_all(
            f"SELECT open_time, close_time FROM {table} WHERE open_time >= :lo AND open_time < :hi "
            "ORDER BY open_time LIMIT 101", {"lo": utc(end-100*HOUR), "hi": utc(end)})
    by_open = {r["open_time"]: r["close_time"] for r in rows}
    known = {t for t in range(end-100*HOUR, end, HOUR) if by_open.get(utc(t)) == utc(t+HOUR-1)}
    if len(known) != len(rows):
        raise ValueError("已有小时行情错位或重复")
    if not known:
        return None
    return next((t for t in range(min(known)+HOUR, min(max(known), normal_start), HOUR)
                 if t not in known), None)


def validated_hour(raw, target):
    if (len(raw) < 11 or any(type(raw[i]) is not int for i in (0, 6, 8))
            or raw[0] != target or target % HOUR or raw[6] != target+HOUR-1 or raw[8] < 0
            or not utc_writer(target)):
        raise ValueError("历史小时边界、时区或笔数不符")
    try:
        values = [Decimal(str(v)) for v in raw[:11]]
    except InvalidOperation as exc:
        raise ValueError("历史数值非法") from exc
    _, op, high, low, close, vol, _, quote, _, buy, buy_quote = values
    if (not all(v.is_finite() for v in values)
            or not 0 < low <= min(op, close) <= max(op, close) <= high
            or not 0 <= buy <= vol or not 0 <= buy_quote <= quote):
        raise ValueError("历史价格或成交量异常")
    return dict(zip(FIELDS, values), open_time=utc(target), close_time=utc(raw[6]), trade_count=raw[8])


async def insert_missing(db, symbol, target, candidates):
    if len(candidates) != 1:
        raise ValueError("未返回唯一历史行情")
    values = validated_hour(candidates[0], target)
    table = build_kline_table_name(symbol, "1h", registry=registry)
    async with db.get_connection() as conn:
        rows = await conn.fetch_all(
            f"INSERT INTO {table} ({', '.join(FIELDS)}) VALUES ({', '.join(':'+k for k in FIELDS)}) "
            "ON CONFLICT (open_time) DO NOTHING RETURNING open_time", values)
        if rows:
            logger.info(f"{symbol} 已补一根小时行情 {target}")
            return 1
        existing = await conn.fetch_all(f"SELECT * FROM {table} WHERE open_time = :target",
                                        {"target": values["open_time"]})
        if not existing or any(dict(existing[0]).get(k) != v for k, v in values.items()):
            logger.error(f"{symbol} 小时行情并发冲突且内容不符，保留原值 {target}")
        return 0
