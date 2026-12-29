"""两版 MTPCS 共用的入场判断。授权、报价读取和执行仍归各自策略。"""
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Mapping, NamedTuple, Optional, Protocol, Union, cast


class _Position(Protocol):
    current_quantity: Decimal
    direction: Optional[str]
    tp1_hit: bool
    tp2_hit: bool
    entry_price: Optional[Decimal]


class MTPCSRoute(Enum):
    OPEN = auto()
    CHECK_PROFIT = auto()


class EntryRejection(NamedTuple):
    reason: str
    details: Mapping[str, Any]


def mtpcs_entry_route(
    position: Optional[_Position], signal: Mapping[str, Any],
) -> Union[MTPCSRoute, EntryRejection]:
    """保持清仓、反向、止盈的优先级，只有同向未止盈持仓需要查询浮盈。"""
    if position is None or position.current_quantity <= 0:
        return MTPCSRoute.OPEN
    if position.direction != signal["direction"]:
        return EntryRejection("反向信号拒绝加仓", {
            "position_direction": position.direction, "signal_direction": signal["direction"],
        })
    if position.tp1_hit or position.tp2_hit:
        return EntryRejection("已进入分批止盈，拒绝加仓", {
            "tp1_hit": position.tp1_hit, "tp2_hit": position.tp2_hit,
        })
    return MTPCSRoute.CHECK_PROFIT


def mtpcs_quote_allows_add(position: _Position, current_price: Optional[Decimal]) -> bool:
    """在策略已检查入场价后比较报价。无报价沿用旧版放行语义。"""
    if current_price is None:
        return True
    if position.direction == "LONG":
        return current_price > cast(Decimal, position.entry_price)
    return current_price < cast(Decimal, position.entry_price)
