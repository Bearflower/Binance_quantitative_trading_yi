"""User Data Stream 原始事件解析与幂等键生成。

只做结构化提取与校验，不解释交易语义；原始 JSON 完整保留用于审计。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _str_or_none(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def parse_event(raw: Any, account_id: str, received_at_ms: int) -> Optional[Dict[str, Any]]:
    """解析一条用户数据流事件；非法结构返回 None（不抛异常打断收流）。"""
    if not isinstance(raw, dict) or not account_id:
        return None
    event_type = raw.get("e")
    if not isinstance(event_type, str) or not event_type.strip():
        return None
    event_type = event_type.strip()
    event_time = _int_or_none(raw.get("E"))
    if event_time is None or event_time <= 0:
        event_time = _int_or_none(raw.get("T"))
    if event_time is None or event_time <= 0:
        return None
    transaction_time = _int_or_none(raw.get("T"))
    symbol = None
    order_id = None
    trade_id = None
    client_order_id = None
    if event_type == "ORDER_TRADE_UPDATE":
        order = raw.get("o")
        if isinstance(order, dict):
            symbol = _str_or_none(order.get("s"))
            order_id = _int_or_none(order.get("i"))
            trade_id = _int_or_none(order.get("t"))
            client_order_id = _str_or_none(order.get("c"))
            order_time = _int_or_none(order.get("T"))
            if order_time is not None and order_time > 0:
                transaction_time = order_time
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "account_id": account_id,
        "event_type": event_type,
        "event_time_ms": event_time,
        "transaction_time_ms": transaction_time,
        "symbol": symbol,
        "order_id": order_id,
        "trade_id": trade_id,
        "client_order_id": client_order_id,
        "dedupe_key": f"{event_type}:{digest}",
        "raw_json": canonical,
        "received_at_ms": received_at_ms,
    }
