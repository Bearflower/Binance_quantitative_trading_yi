"""K 线 WebSocket 实时流采集。

用合约合并流（wss://fstream.binance.com/market/stream?streams=<sym>@kline_<interval>/...）
替代 REST 定时轮询：只在 K 线收盘（k.x=True）时把终值交给 on_kline 入库。
- 币安已迁移至 /market/stream；旧 /stream 仍可握手但静默不推送行情（2026-12-30 生产故障根因）。
- 按 WS_MAX_STREAMS_PER_CONN 把 (symbol, interval) 订阅切分成多批，每批一条连接；
- 单条连接失败/重连不影响其他连接；
- 有效消息看门狗：超过 WS_MESSAGE_TIMEOUT_SECONDS 未收到 K 线事件即强制重连并回填；
- 连接仅在收到首条有效 K 线事件后才计为已连接（不再以握手成功冒充连接正常）；
- 指数退避重连（起点与封顶可配置），重连处触发缺口回填回调；
- 订阅集合变化时重连（按新集合切批重建）。

所有网络交互通过 settings 注入的工厂完成，测试中可整体 mock。
"""
import asyncio
import json
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import aiohttp

from shared.utils.logger import get_logger
from models.kline import KlineData

logger = get_logger(__name__)

# Binance 合约合并流消息结构：{"stream": "<sym>@kline_<interval>", "data": {"e": "kline", "k": {...}}}
_KLINE_EVENT = "kline"
_DEFAULT_STREAM_PATH = "/market/stream"
_DEFAULT_MESSAGE_TIMEOUT_SECONDS = 60.0


def parse_kline_stream(payload) -> Optional[KlineData]:
    """解析合并流消息；仅当 e == "kline" 且 k.x 为 True（K 线收盘）时返回可入库数据。

    字段非法、非 kline 事件、未收盘（x=False）一律返回 None。
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("e") != _KLINE_EVENT:
        return None
    kline = data.get("k")
    if not isinstance(kline, dict) or kline.get("x") is not True:
        return None
    try:
        return KlineData(
            symbol=kline["s"],
            interval=kline["i"],
            open_time=int(kline["t"]),
            open_price=float(kline["o"]),
            high_price=float(kline["h"]),
            low_price=float(kline["l"]),
            close_price=float(kline["c"]),
            volume=float(kline["v"]),
            close_time=int(kline["T"]),
            quote_volume=float(kline["q"]),
            trade_count=int(kline["n"]),
            taker_buy_volume=float(kline["V"]),
            taker_buy_quote_volume=float(kline["Q"]),
        )
    except (KeyError, TypeError, ValueError):
        # 字段缺失或非法（非数值/无法转 int/float）：丢弃该条，不抛
        return None


def _subscription_key(symbol: str, interval: str) -> str:
    """构造单条流名：小写 symbol + @kline_<interval>。"""
    return f"{symbol.lower()}@kline_{interval}"


def _build_stream_url(
    base_url: str, stream_names: List[str], stream_path: str = _DEFAULT_STREAM_PATH
) -> str:
    """由流名列表构造合约合并流 URL（默认 /market/stream）。"""
    path = (stream_path or _DEFAULT_STREAM_PATH).strip()
    if not path.startswith("/"):
        path = "/" + path
    return f"{base_url.rstrip('/')}{path}?streams={'/'.join(stream_names)}"


def _is_valid_kline_event(payload, allowed_streams: Set[str]) -> bool:
    """判断消息是否为订阅集合内、正文完整且标的/周期一致的 kline 事件。

    用于看门狗活性判定：无效 `{}`、仅事件名无正文、非订阅流、缺 o/h/l/c/v/q/n/V/Q
    或数值非法（负量、非法价、低高倒挂等）一律不计入有效消息。
    残缺消息不得重置看门狗/续命，否则持续残缺推送会冒充「流正常」而永不重连。

    07 修复：看门狗校验与正式解析入库所需字段保持一致——kline 字典必须含
    `n`（成交笔数）、`V`（主动买入成交量）、`Q`（主动买入成交额）三个键且不为
    None；缺任一字段、负数、非数值均视为残缺，不续命、不重置看门狗。
    """
    if not isinstance(payload, dict):
        return False
    name = payload.get("stream")
    if not isinstance(name, str) or name not in allowed_streams:
        return False
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("e") != _KLINE_EVENT:
        return False
    kline = data.get("k")
    if not isinstance(kline, dict):
        return False
    symbol = kline.get("s")
    interval = kline.get("i")
    if not isinstance(symbol, str) or not isinstance(interval, str):
        return False
    if f"{symbol.lower()}@kline_{interval}" != name:
        return False
    if type(kline.get("t")) is not int or type(kline.get("T")) is not int:
        return False
    if not isinstance(kline.get("x"), bool):
        return False
    # 07 修复：n/V/Q 必须存在且非 None（与 parse_kline_stream 正式入库所需字段一致）。
    # 缺任一字段即视为残缺消息，不续命、不标记已连接。
    if kline.get("n") is None or kline.get("V") is None or kline.get("Q") is None:
        return False
    # 07 修复：正文数值字段 o/h/l/c/v/q/n/V/Q 必须存在且合法（复用 freshness.validate_values，
    # 不重复造轮子）。校验不通过视为残缺消息，不续命、不标记已连接。
    # interval 传空串：看门狗只关心价格/成交量是否合法，不强制 t/T 周期对齐
    # （那属于数据质量，由入库端 store_kline_stream 的 validate_kline 兜底）。
    from core.freshness import validate_values

    error = validate_values(
        open_time_ms=kline.get("t"),
        close_time_ms=kline.get("T"),
        open_price=kline.get("o"),
        high_price=kline.get("h"),
        low_price=kline.get("l"),
        close_price=kline.get("c"),
        volume=kline.get("v"),
        quote_volume=kline.get("q"),
        trade_count=kline.get("n"),
        taker_buy_volume=kline.get("V"),
        taker_buy_quote_volume=kline.get("Q"),
        interval="",
    )
    if error:
        return False
    return True


def _normalize_pairs(pairs) -> List[Tuple[str, str]]:
    """规范化精确订阅组合：去重、保留顺序（symbol 大写、interval 原样）。"""
    normalized = []
    seen = set()
    for symbol, interval in pairs or []:
        key = (str(symbol).strip().upper(), str(interval).strip())
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        normalized.append(key)
    return normalized


def _chunk_pairs(pairs: List[Tuple[str, str]], max_per_conn: int) -> List[List[str]]:
    """把精确 (symbol, interval) 组合按每批 max_per_conn 切分为流名。"""
    names = [_subscription_key(s, i) for s, i in pairs]
    return [names[i:i + max_per_conn] for i in range(0, len(names), max_per_conn)] or [[]]


def _chunk_streams(symbols: List[str], intervals: List[str], max_per_conn: int) -> List[List[str]]:
    """把 (symbol × interval) 订阅名按每批 max_per_conn 切分（兼容旧调用）。"""
    names = [_subscription_key(s, i) for s in symbols for i in intervals]
    return [names[i:i + max_per_conn] for i in range(0, len(names), max_per_conn)] or [[]]


class _Connection:
    """单批订阅的一条 WebSocket 连接：负责连接、收流、退避重连与缺口回填触发。"""

    def __init__(self, stream_names: List[str], on_kline, settings, gap_backfill, ws_factory, on_state):
        self.stream_names = stream_names
        self.on_kline = on_kline
        self.settings = settings
        self.gap_backfill = gap_backfill
        self.ws_factory = ws_factory
        self.on_state = on_state
        self._backoff = float(settings.WS_RECONNECT_INITIAL_SECONDS)
        self._closed = False
        self._ws = None
        self._session = None
        self._connected_reported = False
        self.last_message_at: Optional[float] = None

    async def _report_connected_once(self):
        """收到首条有效 K 线事件后才上报已连接，避免握手成功即被视为正常。"""
        if not self._connected_reported:
            self._connected_reported = True
            await self.on_state(connected=True)

    async def run(self):
        """持续运行本连接：连接→收流→异常退避重连，直到 close()。"""
        while not self._closed:
            try:
                stream_path = getattr(self.settings, "WS_STREAM_PATH", _DEFAULT_STREAM_PATH)
                url = _build_stream_url(
                    self.settings.WS_BASE_URL, self.stream_names, stream_path
                )
                self._session, self._ws = await self.ws_factory(url, heartbeat=self.settings.WS_HEARTBEAT_SECONDS)
                self._backoff = float(self.settings.WS_RECONNECT_INITIAL_SECONDS)
                await self._consume()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    f"K 线 WS 连接异常（{len(self.stream_names)} 条流）："
                    f"{type(exc).__name__}: {exc}"
                )
            finally:
                await self._close_transport()
                if self._connected_reported:
                    self._connected_reported = False
                    await self.on_state(connected=False)
            if self._closed:
                break
            # 指数退避重连，封顶可配置
            await asyncio.sleep(self._backoff)
            self._backoff = min(self._backoff * 2, float(self.settings.WS_RECONNECT_MAX_SECONDS))
            if self._closed:
                break
            # 断流/异常后触发缺口回填（按数据库最后可信 K 线自动计算缺口）
            try:
                await self.gap_backfill(self.stream_names)
            except Exception as exc:
                logger.warning(f"K 线 WS 重连后缺口回填失败：{type(exc).__name__}: {exc}")

    async def _consume(self):
        """从 WebSocket 持续读取消息并解析入库；按最后有效行情消息计算看门狗超时。"""
        message_timeout = float(
            getattr(self.settings, "WS_MESSAGE_TIMEOUT_SECONDS", _DEFAULT_MESSAGE_TIMEOUT_SECONDS)
            or _DEFAULT_MESSAGE_TIMEOUT_SECONDS
        )
        allowed_streams = set(self.stream_names)
        last_valid_at = time.monotonic()
        iterator = self._ws.__aiter__()
        while True:
            remaining = message_timeout - (time.monotonic() - last_valid_at)
            if remaining <= 0:
                raise ConnectionError(
                    f"WebSocket {message_timeout:.0f}s 未收到有效 K 线行情消息（疑似静默断流）"
                )
            try:
                raw = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise ConnectionError(
                    f"WebSocket {message_timeout:.0f}s 未收到有效 K 线行情消息（疑似静默断流）"
                ) from exc
            except StopAsyncIteration:
                return
            if raw.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionError("WebSocket 收到 ERROR 帧")
            if raw.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE):
                return
            if raw.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                payload = json.loads(raw.data)
            except (TypeError, ValueError):
                continue
            if not _is_valid_kline_event(payload, allowed_streams):
                # 无效/空消息不重置看门狗，持续收到垃圾消息仍会触发超时
                continue
            # 有效 kline 事件（含未收盘推送）才证明流仍在正常推送
            last_valid_at = time.monotonic()
            self.last_message_at = last_valid_at
            await self._report_connected_once()
            kline = parse_kline_stream(payload)
            if kline is not None:
                await self.on_kline(kline)

    async def _close_transport(self):
        """关闭当前连接与会话。"""
        for closer in (self._ws, self._session):
            if closer is None:
                continue
            try:
                close = getattr(closer, "close", None)
                if close is not None:
                    await close() if asyncio.iscoroutinefunction(close) else close()
            except Exception as exc:
                # 关闭失败不静默：记录 debug 日志，仍置空引用以继续清理其余资源
                logger.debug(
                    f"K 线 WS 关闭传输失败：{type(exc).__name__}: {exc}"
                )
        self._ws = None
        self._session = None

    async def close(self):
        """标记关闭并释放传输。"""
        self._closed = True
        await self._close_transport()


class KlineStream:
    """K 线 WebSocket 实时流管理器：按订阅集合分批建立/重建连接。"""

    def __init__(self, symbols=None, intervals=None, on_kline=None, settings=None,
                 gap_backfill=None, ws_factory=None, pairs=None):
        """
        Args:
            symbols: 订阅标的列表（未传 pairs 时与 intervals 做笛卡尔组合，兼容旧调用）
            intervals: 订阅周期列表
            on_kline: 收盘 K 线入库回调 async (KlineData) -> None
            settings: 配置（提供 WS_* 项）
            gap_backfill: 重连后缺口回填回调 async (stream_names) -> None；None 表示不回填
            ws_factory: 连接工厂 async (url, heartbeat) -> (session, ws)；测试可 mock
            pairs: 精确 (symbol, interval) 订阅组合；提供时忽略 symbols×intervals 笛卡尔组合，
                与定期对账/断流回补共用同一份目标清单
        """
        self.on_kline = on_kline
        self.settings = settings
        self.gap_backfill = gap_backfill or (lambda stream_names: asyncio.sleep(0))
        self.ws_factory = ws_factory or self._default_ws_factory
        self.connections: List[_Connection] = []
        self._tasks: List[asyncio.Task] = []
        self._reconnects = 0
        self._connected_count = 0
        self._closed = False
        # subscribe_set/subscribe_pairs 标记的待重建订阅集合：run() 循环在批次任务收尾后处理
        self._resubscribe_requested = False
        if pairs is not None:
            self.symbols = []
            self.intervals = []
            self.pairs = _normalize_pairs(pairs)
            self._sync_symbol_interval_views()
        else:
            self.symbols = list(symbols or [])
            self.intervals = list(intervals or [])
            self.pairs = _normalize_pairs(
                [(s, i) for s in self.symbols for i in self.intervals]
            )

    def _sync_symbol_interval_views(self):
        self.symbols = list(dict.fromkeys(s for s, _ in self.pairs))
        self.intervals = list(dict.fromkeys(i for _, i in self.pairs))

    async def _default_ws_factory(self, url: str, heartbeat: int):
        """在线 WS 连接（aiohttp）；返回 (session, ws)。"""
        session = aiohttp.ClientSession()
        try:
            ws = await session.ws_connect(url, heartbeat=heartbeat)
        except Exception:
            await session.close()
            raise
        return session, ws

    async def _on_connection_state(self, connected: bool):
        """统计连接状态：每批连接上下线计数与重连次数。"""
        self._connected_count += 1 if connected else -1
        if not connected:
            self._reconnects += 1

    def subscribe_set(self, symbols, intervals):
        """按 symbols×intervals 更新订阅集合（兼容旧调用）；推荐使用 subscribe_pairs。"""
        new_symbols = list(symbols or [])
        new_intervals = list(intervals or [])
        new_pairs = _normalize_pairs(
            [(s, i) for s in new_symbols for i in new_intervals]
        )
        if new_symbols == self.symbols and new_intervals == self.intervals:
            return
        self.symbols = new_symbols
        self.intervals = new_intervals
        self.pairs = new_pairs
        self._resubscribe_requested = True
        # 关闭旧批次连接（conn.run 检测 _closed 后 break），让 run() 循环 gather 返回并重建
        asyncio.ensure_future(self._teardown_connections())

    def subscribe_pairs(self, pairs):
        """按精确 (symbol, interval) 清单更新订阅集合；与对账/断流回补共用同一清单。"""
        new_pairs = _normalize_pairs(pairs)
        if set(new_pairs) == set(self.pairs):
            return
        self.pairs = new_pairs
        self._sync_symbol_interval_views()
        self._resubscribe_requested = True
        asyncio.ensure_future(self._teardown_connections())

    async def _teardown_connections(self):
        """关闭所有现有连接（用于订阅集合变化或整体关闭）。"""
        for conn in self.connections:
            try:
                await conn.close()
            except Exception as exc:
                # 关闭旧连接失败不静默：记录 debug 日志，继续关闭其余连接
                logger.debug(
                    f"K 线 WS 关闭旧批次连接失败：{type(exc).__name__}: {exc}"
                )
        self.connections = []

    def _build_connections(self):
        """按当前精确订阅集合切批，构造连接列表（不再做全交叉）。"""
        batches = _chunk_pairs(
            self.pairs, self.settings.WS_MAX_STREAMS_PER_CONN
        )
        self.connections = [
            _Connection(batch, self.on_kline, self.settings, self.gap_backfill,
                        self.ws_factory, self._on_connection_state)
            for batch in batches if batch
        ]

    async def run(self):
        """启动全部批次连接并持续运行，直到 close()。

        订阅集合（subscribe_set）变化时：先关闭旧批次全部连接，再按新集合切批重建；
        每条新连接各自保留指数退避重连与重连后缺口回填语义（见 _Connection.run）。
        """
        try:
            while not self._closed:
                self._build_connections()
                self._tasks = [asyncio.create_task(conn.run()) for conn in self.connections]
                try:
                    # 等待批次任务收尾：整体关闭，或订阅集合变更导致旧连接全部 close
                    await asyncio.gather(*self._tasks, return_exceptions=False)
                finally:
                    # 释放旧批次传输，避免新旧连接重叠
                    await self._teardown_connections()
                if self._closed or not self._resubscribe_requested:
                    break
                self._resubscribe_requested = False
                logger.info(
                    "K 线 WS 订阅集合已变更，按新集合重建连接："
                    f"{len(self.pairs)} 条精确订阅（{len(self.symbols)} 个标的）"
                )
        except asyncio.CancelledError:
            raise
        finally:
            await self.close()

    async def close(self):
        """关闭所有连接并取消任务。"""
        self._closed = True
        await self._teardown_connections()
        for task in self._tasks:
            task.cancel()
        self._tasks = []

    def stats(self) -> Dict:
        """只读统计：已连接批次数与累计重连次数。"""
        return {
            "ws_connected": max(self._connected_count, 0),
            "ws_reconnects": self._reconnects,
        }
