"""新币开仓判断。调用方负责 UTC 换日、报价采集、影子留痕和实际委托。"""
from typing import Container, NamedTuple, Optional


class Rejection(NamedTuple):
    warning: str
    reason: str


def symbol_rejection(
    symbol: str, traded_symbols: Container[str], blacklist: Container[str],
) -> Optional[Rejection]:
    """重复交易优先于永久黑名单，命中任一条件时不触发换日。"""
    if symbol in traded_symbols:
        return Rejection(f"币种已在黑名单中（已交易过）: {symbol}", "该币种已交易过，不可重复开仓")
    if symbol in blacklist:
        return Rejection(f"币种在永久黑名单中: {symbol}", "币种在永久黑名单中")
    return None


def daily_limit_rejection(count: int, limit: int) -> Optional[Rejection]:
    """按换日后的实际计数判断，当天额度为零时同样拒绝。"""
    if count >= limit:
        return Rejection(f"今日开仓已达上限: {count}/{limit}", f"今日开仓已达上限({count}/{limit})")
    return None


def exceeds_reference(price: float, reference_high: Optional[float]) -> bool:
    """首次报价和执行前复查共用信号生成时的固定高点，触及高点仍允许。"""
    if not reference_high:
        return False
    return reference_high > 0 and price > reference_high
