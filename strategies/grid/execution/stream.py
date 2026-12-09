"""PM user data stream with explicit reconnect and REST reconciliation hooks."""

import asyncio
import json
import re
import logging
import time
from contextlib import asynccontextmanager
from typing import Awaitable, Callable, Optional

import aiohttp
from .read_recovery import ExchangeReadUnavailable, QuotaDeferred

from shared.binance_api import BinanceAPIError


logger = logging.getLogger(__name__)


@asynccontextmanager
async def receive_frames(socket, *, capacity=256, on_unavailable=None, on_collect=None):
    """Continuously drain control frames with bounded, ordered event buffering."""
    if capacity < 1:
        raise ValueError("invalid stream queue capacity")
    queue = asyncio.Queue(maxsize=capacity)
    changed = asyncio.Event()
    connected = True
    failure = None
    terminal_types = (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE,
                      aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR)

    def unavailable():
        nonlocal connected
        connected = False
        changed.set()
        if on_unavailable:
            on_unavailable()

    async def read():
        nonlocal failure
        try:
            while True:
                message = await socket.receive()
                if message.type == aiohttp.WSMsgType.TEXT and on_collect:
                    event = json.loads(message.data)
                    if not isinstance(event, dict):
                        raise ValueError("malformed user stream event")
                    on_collect(event)  # Durable commit precedes in-memory buffering.
                if message.type in terminal_types:
                    unavailable()
                try:
                    queue.put_nowait(message)
                    changed.set()
                except asyncio.QueueFull:
                    failure = RuntimeError("user stream queue overflow")
                    unavailable()
                    return
                if not connected:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = exc
            unavailable()

    reader = asyncio.create_task(read())

    async def next_frame():
        if failure is not None:
            raise failure
        async def available():
            while True:
                if failure is not None:
                    raise failure
                if not queue.empty():
                    return queue.get_nowait()
                if reader.done():
                    raise RuntimeError("user stream reader stopped")
                changed.clear()
                await changed.wait()
        return await asyncio.wait_for(available(), timeout=60)

    next_frame.connected = lambda: connected
    try:
        yield next_frame
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def user_stream_url(mode: str, listen_key: str,
                    testnet_base: Optional[str] = None, *, pm: bool = True) -> str:
    if not isinstance(listen_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", listen_key):
        raise ValueError("invalid user stream listen key")
    if mode == "live":
        base = "wss://fstream.binance.com/" + ("pm" if pm else "private")
    elif mode == "testnet":
        if not testnet_base or not testnet_base.startswith("wss://"):
            raise ValueError("testnet WebSocket endpoint must be verified and explicit")
        base = testnet_base.rstrip("/")
    else:
        raise ValueError("user stream requires testnet or live mode")
    return base + "/ws/" + listen_key


class UserStream:
    def __init__(self, exchange, mode: str,
                 on_event: Callable[[dict], Awaitable[None]],
                 on_reconnect: Callable[[], Awaitable[None]],
                 on_disconnect: Callable[[], Awaitable[None]],
                 on_idle: Callable[[], Awaitable[None]],
                 *, testnet_base: Optional[str] = None, pm: bool = True, on_collect=None):
        self.exchange = exchange
        self.mode = mode
        self.pm = pm
        self.on_event = on_event
        self.on_reconnect = on_reconnect
        self.on_disconnect = on_disconnect
        self.on_idle = on_idle
        self.testnet_base = testnet_base
        self.ready = False
        self.collecting = False
        self.startup_done = asyncio.Event()
        self.on_collect = on_collect
        self.disconnect_stage = None
        # 数据流不可用起始墙钟毫秒，仅 ready 恢复时清空
        self.down_since_ms: Optional[int] = None

    def _unavailable(self):
        self.ready = self.collecting = False
        # 首次进入不可用状态时记录墙钟；后续 _unavailable 不覆盖
        # monkeypatch 替换 time 模块时（如测试里仅注入 monotonic）安全降级为 None
        if self.down_since_ms is None:
            try:
                self.down_since_ms = int(time.time() * 1000)
            except AttributeError:
                pass

    async def _deliver(self, message):
        if message.type == aiohttp.WSMsgType.TEXT:
            event = json.loads(message.data)
            if not isinstance(event, dict):
                raise ValueError("malformed user stream event")
            if event.get("e") == "listenKeyExpired":
                raise RuntimeError("listen key expired")
            await self.on_event(event)
        elif message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE,
                              aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
            raise RuntimeError("user stream disconnected")

    async def _bootstrap(self, next_frame):
        while next_frame.connected():
            try:
                await self.on_reconnect()
                return
            except ExchangeReadUnavailable:
                # Keep collecting and process fills while waiting for a complete
                # REST batch. No trading-ready flag is set by this retry.
                retry_at = time.monotonic() + 5
                while next_frame.connected() and time.monotonic() < retry_at:
                    try:
                        message = await asyncio.wait_for(next_frame(), retry_at-time.monotonic())
                    except asyncio.TimeoutError:
                        break
                    await self._deliver(message)
        raise RuntimeError("collector unavailable during startup reconciliation")

    async def run_forever(self) -> None:
        while True:
            stage = 'listen_key_create'
            socket = None
            try:
                lease_confirmed_at = time.monotonic()  # conservative request-start anchor
                key = await self.exchange.start_user_stream()
                url = user_stream_url(self.mode, key, self.testnet_base, pm=self.pm)
                async with aiohttp.ClientSession() as session:
                    stage = 'websocket_handshake'
                    async with session.ws_connect(url, heartbeat=45) as socket, receive_frames(
                            socket, on_unavailable=self._unavailable, on_collect=self.on_collect) as next_frame:
                        stage = 'reconcile'
                        self.collecting = True
                        self.startup_done.set()
                        await self._bootstrap(next_frame)
                        lease_deadline = lease_confirmed_at + 55 * 60
                        if not lease_confirmed_at <= time.monotonic() < lease_deadline:
                            stage = 'renewal_deadline'
                            raise RuntimeError('listen key renewal deadline expired')
                        self.ready = next_frame.connected()
                        if self.ready:
                            self.down_since_ms = None
                            logger.info("grid user stream ready after reconciliation")
                        connected_at = time.monotonic()
                        keepalive_at = lease_confirmed_at + 30 * 60
                        renewal_log_at = float('-inf')
                        while time.monotonic() - connected_at < 23 * 60 * 60:
                            now = time.monotonic()
                            if not lease_confirmed_at <= now < lease_deadline:
                                stage = 'renewal_deadline'
                                raise RuntimeError('listen key renewal deadline expired')
                            if now >= keepalive_at:
                                stage = 'renew'
                                attempt_started = now
                                try:
                                    try:
                                        renewed = await asyncio.wait_for(self.exchange.keepalive_user_stream(),
                                                                         timeout=lease_deadline-now)
                                    except asyncio.TimeoutError:
                                        stage = 'renewal_deadline'
                                        raise RuntimeError('listen key renewal result not confirmed before deadline') from None
                                except QuotaDeferred as exc:
                                    if (not exc.before_transport or getattr(exc, 'uncertain_write', False)
                                            or not next_frame.connected()):
                                        raise
                                    now = time.monotonic()
                                    if not lease_confirmed_at <= now < lease_deadline:
                                        stage = 'renewal_deadline'
                                        raise RuntimeError('listen key renewal deadline expired') from None
                                    keepalive_at = min(lease_deadline, now + 5)
                                    if now - renewal_log_at >= 30:
                                        logger.info('grid renewal deferred before transport: kind=%s lease_remaining_seconds=%s budget=%s',
                                                    exc.kind, int(lease_deadline-now), getattr(exc,'budget_details',None))
                                        renewal_log_at = now
                                else:
                                    if not lease_confirmed_at <= time.monotonic() < lease_deadline:
                                        stage = 'renewal_deadline'
                                        raise RuntimeError('listen key renewal completed after deadline')
                                    if renewed != key:
                                        raise RuntimeError("listen key changed")
                                    lease_confirmed_at = attempt_started
                                    lease_deadline = lease_confirmed_at + 55 * 60
                                    keepalive_at = lease_confirmed_at + 30 * 60
                                    logger.info("grid user stream renewed")
                            wait_seconds = max(.001, min(60, keepalive_at-time.monotonic(),
                                                         lease_deadline-time.monotonic()))
                            try:
                                stage = 'receive'
                                message = await asyncio.wait_for(next_frame(), timeout=wait_seconds)
                            except asyncio.TimeoutError:
                                if wait_seconds < 60:
                                    continue  # Renewal timer, not an account-idle audit.
                                stage = 'idle reconciliation'
                                await self.on_idle()
                                continue
                            if message.type == aiohttp.WSMsgType.TEXT:
                                event = json.loads(message.data)
                                if not isinstance(event, dict):
                                    raise ValueError("malformed user stream event")
                                if event.get("e") == "listenKeyExpired":
                                    stage = 'listenKeyExpired'
                                    raise RuntimeError("listen key expired")
                                stage = 'account event'
                                await self.on_event(event)
                            elif message.type in (aiohttp.WSMsgType.CLOSED,
                                                  aiohttp.WSMsgType.CLOSE,
                                                  aiohttp.WSMsgType.CLOSING,
                                                  aiohttp.WSMsgType.ERROR):
                                stage = f"websocket_{message.type.name.lower()}"
                                raise RuntimeError("user stream disconnected")
            except asyncio.CancelledError:
                self._unavailable()
                self.startup_done.set()
                self.disconnect_stage = "shutdown"
                logger.info("grid user stream shutting down: stage=%s", stage)
                await self.on_disconnect()
                raise
            except Exception as exc:
                self._unavailable()
                self.startup_done.set()
                self.disconnect_stage = stage
                # Exception text and WebSocket close reasons may contain private data.
                close_code = socket.close_code if socket is not None else None
                socket_error = socket.exception() if socket is not None else None
                logger.warning("grid user stream interrupted: stage=%s type=%s api_code=%s ws_close_code=%s ws_error_type=%s",
                               stage, type(exc).__name__, exc.code if isinstance(exc, BinanceAPIError) else None,
                               close_code if isinstance(close_code, int) else None,
                               type(socket_error).__name__ if isinstance(socket_error, BaseException) else None)
                await self.on_disconnect()
                await asyncio.sleep(5)
            else:
                self._unavailable()
                self.startup_done.set()
                self.disconnect_stage = "scheduled_rotation"
                logger.info("grid user stream rotating after scheduled connection lifetime")
                await self.on_disconnect()
