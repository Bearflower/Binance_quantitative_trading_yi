"""aggTrade WebSocket 增量流：消息解析与连接工厂（公共行情，不调用交易接口）。

币安 USDⓈ-M 合约 aggTrade 推送字段与 REST 一致：
    e=aggTrade, s=symbol, a=agg_trade_id, p=price, q=quantity,
    f=first_trade_id, l=last_trade_id, T=trade_time_ms, m=is_buyer_maker。
支持单流原始消息与合并流 {"stream": ..., "data": ...} 两种封装。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import aiohttp

from .config import CollectorConfig
from .models import REST_FIELD_MAP, normalize_trade

logger = logging.getLogger(__name__)


def build_agg_trade_stream_url(cfg: CollectorConfig) -> str:
    """构造单品种 aggTrade 原始流 URL。"""
    base = cfg.ws_base_url.rstrip("/")
    path = cfg.ws_stream_path if cfg.ws_stream_path.startswith("/") else "/" + cfg.ws_stream_path
    return f"{base}{path}/{cfg.symbol.lower()}@aggTrade"


def parse_agg_trade_message(payload: Any, symbol: str,
                            received_at_ms: int) -> Optional[Dict]:
    """解析 aggTrade WS 消息并归一化；非 aggTrade/品种不符/字段非法返回 None。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict) or data.get("e") != "aggTrade":
        return None
    if str(data.get("s", "")).upper() != symbol.upper():
        return None
    try:
        return normalize_trade(data, REST_FIELD_MAP, symbol, received_at_ms)
    except (ValueError, TypeError, KeyError) as exc:
        logger.warning("丢弃非法 aggTrade WS 消息: %s", exc)
        return None


async def default_ws_factory(url: str, heartbeat: float):
    """在线 WS 连接（aiohttp）；返回 (session, ws)。"""
    session = aiohttp.ClientSession()
    try:
        ws = await session.ws_connect(url, heartbeat=heartbeat)
    except Exception:
        await session.close()
        raise
    return session, ws
