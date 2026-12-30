"""K 线行情新鲜度与完整性校验（唯一定义处）。

用于：
- WebSocket 收盘行情合法性校验（时间边界、OHLC、成交量）。
- REST 历史缺口回补的逐根校验。
- `/health`、`/klines/latest`、宿主机巡检与每日日报的时效性判定。

时间口径：K 线表以 UTC 无时区的 naive datetime 存储，毫秒时间戳为 UTC epoch。
"""
import calendar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, Mapping, Optional

INTERVAL_MS = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
}


def interval_ms(interval: str) -> Optional[int]:
    """返回周期毫秒数；未知周期返回 None（不做边界强制校验）。"""
    return INTERVAL_MS.get(interval)


def expected_latest_open_ms(interval: str, now_ms: int) -> int:
    """当前时刻应已收盘的最新一根 K 线的开盘时间（毫秒）。"""
    step = interval_ms(interval)
    if step is None:
        raise ValueError(f"未知周期：{interval}")
    return now_ms // step * step - step


def utc_ms_from_db(value) -> Optional[int]:
    """把数据库 naive UTC datetime / 毫秒整数转为 UTC 毫秒时间戳（与进程时区无关）。"""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # naive 值按 UTC 解释：用 calendar.timegm 避免依赖进程本地时区且不丢毫秒
            return calendar.timegm(value.utctimetuple()) * 1000 + value.microsecond // 1000
        return int(value.timestamp() * 1000)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def assess(
    interval: str,
    latest_open_ms: Optional[int],
    now_ms: int,
    max_lag_bars: int = 0,
) -> Dict:
    """按最新已收盘 K 线评估行情新鲜度。

    fresh 要求：最新 K 线开盘时间对齐周期边界、不晚于应有最新一根，
    且落后根数不超过 max_lag_bars（默认 0，即必须包含最新已收盘一根）。
    """
    step = interval_ms(interval)
    result = {
        "interval": interval,
        "fresh": False,
        "latest_open_time": latest_open_ms,
        "expected_open_time": None,
        "lag_bars": None,
        "reason": "",
    }
    if step is None:
        result["reason"] = "unknown_interval"
        return result
    expected = expected_latest_open_ms(interval, now_ms)
    result["expected_open_time"] = expected
    if type(now_ms) is not int or now_ms <= 0 or type(max_lag_bars) is not int or max_lag_bars < 0:
        result["reason"] = "invalid_clock"
        return result
    if type(latest_open_ms) is not int or latest_open_ms <= 0:
        result["reason"] = "no_kline"
        return result
    if latest_open_ms % step != 0:
        result["reason"] = "misaligned_open_time"
        return result
    if latest_open_ms > expected:
        result["reason"] = "future_kline"
        return result
    lag_ms = expected - latest_open_ms
    lag_bars = lag_ms // step
    result["lag_bars"] = lag_bars
    if lag_bars > max_lag_bars:
        result["reason"] = "stale"
        return result
    result["fresh"] = True
    result["reason"] = "fresh"
    return result


def _decimal(value):
    if value is None or isinstance(value, bool):
        raise InvalidOperation
    return Decimal(str(value))


def validate_values(
    *,
    open_time_ms: Optional[int],
    close_time_ms: Optional[int],
    open_price,
    high_price,
    low_price,
    close_price,
    volume,
    quote_volume,
    trade_count,
    taker_buy_volume=None,
    taker_buy_quote_volume=None,
    interval: str = "",
) -> Optional[str]:
    """校验单根 K 线时间边界与 OHLC/成交量；合法返回 None，否则返回原因。"""
    step = interval_ms(interval)
    if type(open_time_ms) is not int or type(close_time_ms) is not int or open_time_ms <= 0:
        return "invalid_time_boundary"
    if step is not None:
        if open_time_ms % step != 0:
            return "open_time_not_aligned"
        if close_time_ms != open_time_ms + step - 1:
            return "close_time_not_matching_interval"
    elif close_time_ms <= open_time_ms:
        return "invalid_time_boundary"
    try:
        op = _decimal(open_price)
        high = _decimal(high_price)
        low = _decimal(low_price)
        close = _decimal(close_price)
        vol = _decimal(volume)
        quote = _decimal(quote_volume)
    except (InvalidOperation, ValueError, TypeError):
        return "invalid_number"
    for name, value in (("open", op), ("high", high), ("low", low), ("close", close),
                        ("volume", vol), ("quote_volume", quote)):
        if not value.is_finite():
            return f"non_finite_{name}"
    if min(op, high, low, close) <= 0:
        return "non_positive_price"
    if low > min(op, close) or high < max(op, close) or low > high:
        return "ohlc_inconsistent"
    if vol < 0 or quote < 0:
        return "negative_volume"
    try:
        count = int(trade_count)
    except (TypeError, ValueError):
        return "invalid_trade_count"
    if count < 0:
        return "negative_trade_count"
    for extra in (taker_buy_volume, taker_buy_quote_volume):
        if extra is None:
            continue
        try:
            parsed = _decimal(extra)
        except (InvalidOperation, ValueError, TypeError):
            return "invalid_taker_volume"
        if not parsed.is_finite() or parsed < 0:
            return "negative_taker_volume"
    return None


def validate_kline(kline) -> Optional[str]:
    """校验 WebSocket/回补产生的 KlineData 对象。"""
    return validate_values(
        open_time_ms=getattr(kline, "open_time", None),
        close_time_ms=getattr(kline, "close_time", None),
        open_price=getattr(kline, "open_price", None),
        high_price=getattr(kline, "high_price", None),
        low_price=getattr(kline, "low_price", None),
        close_price=getattr(kline, "close_price", None),
        volume=getattr(kline, "volume", None),
        quote_volume=getattr(kline, "quote_volume", None),
        trade_count=getattr(kline, "trade_count", None),
        taker_buy_volume=getattr(kline, "taker_buy_volume", None),
        taker_buy_quote_volume=getattr(kline, "taker_buy_quote_volume", None),
        interval=getattr(kline, "interval", ""),
    )


def validate_row(row: Mapping, interval: str) -> Optional[str]:
    """校验数据库读取的一行 K 线（databases Record / dict）。"""
    if not isinstance(row, Mapping):
        try:
            row = dict(row)
        except Exception:  # noqa: BLE001 - 非映射且无法转字典即视为无效行
            return "invalid_row"
    data = row
    return validate_values(
        open_time_ms=utc_ms_from_db(data.get("open_time")),
        close_time_ms=utc_ms_from_db(data.get("close_time")),
        open_price=data.get("open_price"),
        high_price=data.get("high_price"),
        low_price=data.get("low_price"),
        close_price=data.get("close_price"),
        volume=data.get("volume"),
        quote_volume=data.get("quote_volume"),
        trade_count=data.get("trade_count"),
        taker_buy_volume=data.get("taker_buy_volume"),
        taker_buy_quote_volume=data.get("taker_buy_quote_volume"),
        interval=interval,
    )
