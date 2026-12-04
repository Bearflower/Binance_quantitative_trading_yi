import pytest

from strategies.grid.execution.stream import user_stream_url


def test_live_stream_url_uses_pm_listen_key_path():
    assert user_stream_url("live", "abc123") == "wss://fstream.binance.com/pm/ws/abc123"


def test_testnet_requires_explicit_verified_endpoint():
    with pytest.raises(ValueError, match="testnet WebSocket"):
        user_stream_url("testnet", "abc123")
    assert user_stream_url("testnet", "abc123",
        testnet_base="wss://stream.binancefuture.com") == (
        "wss://stream.binancefuture.com/ws/abc123")


def test_rejects_malformed_listen_key():
    with pytest.raises(ValueError):
        user_stream_url("live", "bad/key")


@pytest.mark.asyncio
async def test_idle_control_frames_do_not_starve_listen_key_renewal(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from strategies.grid.execution import stream

    socket = MagicMock()
    async def idle_receive():
        await asyncio.Future()
    socket.receive = AsyncMock(side_effect=idle_receive)
    session = MagicMock()
    session.ws_connect.return_value.__aenter__.return_value = socket
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(stream.aiohttp, 'ClientSession', factory)
    # Simulate a receive that never returns an account message because the
    # library keeps consuming heartbeats. Advance only the stream clock.
    now = [0]
    from types import SimpleNamespace
    monkeypatch.setattr(stream, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    real_wait_for = asyncio.wait_for
    async def idle_frame_wait(awaitable, timeout):
        if getattr(getattr(awaitable, 'cr_code', None), 'co_name', None) != 'next_frame':
            return await real_wait_for(awaitable, timeout)
        awaitable.close()
        now[0] += timeout
        raise asyncio.TimeoutError
    monkeypatch.setattr(stream.asyncio, 'wait_for', idle_frame_wait)
    exchange = MagicMock()
    exchange.start_user_stream = AsyncMock(return_value='abc123')
    exchange.keepalive_user_stream = AsyncMock(side_effect=asyncio.CancelledError)
    idle = AsyncMock()
    client = stream.UserStream(exchange, 'live', AsyncMock(), AsyncMock(), AsyncMock(), idle)
    with pytest.raises(asyncio.CancelledError):
        await client.run_forever()
    assert idle.await_count == 30
    exchange.keepalive_user_stream.assert_awaited_once()


@pytest.mark.asyncio
async def test_websocket_close_logs_stage_and_code_without_private_text(monkeypatch, caplog):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from strategies.grid.execution import stream

    socket = MagicMock(close_code=1006)
    socket.receive = AsyncMock(return_value=stream.aiohttp.WSMessage(
        stream.aiohttp.WSMsgType.ERROR, RuntimeError("private-test-listen-key"), None))
    session = MagicMock()
    session.ws_connect.return_value.__aenter__.return_value = socket
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(stream.aiohttp, "ClientSession", factory)
    exchange = MagicMock()
    exchange.start_user_stream = AsyncMock(return_value="PrivateTestListenKey")
    disconnect = AsyncMock(side_effect=asyncio.CancelledError)
    client = stream.UserStream(exchange, "live", AsyncMock(), AsyncMock(), disconnect, AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await client.run_forever()
    assert client.disconnect_stage == "websocket_error"
    assert "stage=websocket_error" in caplog.text
    assert "ws_close_code=1006" in caplog.text
    assert "private-test-listen-key" not in caplog.text
    assert "PrivateTestListenKey" not in caplog.text

@pytest.mark.asyncio
async def test_bootstrap_quota_keeps_collecting_socket_and_persists_fill(monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock
    from strategies.grid.execution import stream
    from strategies.grid.execution.read_recovery import ExchangeReadUnavailable
    event = {'e': 'ORDER_TRADE_UPDATE', 'o': {'c': 'eg-owned'}}
    frames = asyncio.Queue()
    await frames.put(stream.aiohttp.WSMessage(stream.aiohttp.WSMsgType.TEXT,json.dumps(event),None))
    socket=MagicMock();socket.receive=AsyncMock(side_effect=frames.get)
    session=MagicMock();session.ws_connect.return_value.__aenter__.return_value=socket
    factory=MagicMock();factory.return_value.__aenter__.return_value=session
    monkeypatch.setattr(stream.aiohttp,'ClientSession',factory)
    persisted=[];attempts=[]
    client=None
    async def reconnect():
        attempts.append(1)
        assert client.collecting and not client.ready
        if len(attempts)==1:
            await asyncio.sleep(0)
            raise ExchangeReadUnavailable('quota')
    async def event_handler(raw):
        assert raw in persisted and client.collecting and not client.ready
        raise asyncio.CancelledError
    exchange=MagicMock();exchange.start_user_stream=AsyncMock(return_value='abc')
    client=stream.UserStream(exchange,'live',event_handler,reconnect,AsyncMock(),AsyncMock(),on_collect=persisted.append)
    with pytest.raises(asyncio.CancelledError):await client.run_forever()
    exchange.start_user_stream.assert_awaited_once()
    session.ws_connect.assert_called_once()
    assert persisted==[event] and not client.collecting and not client.ready

@pytest.mark.asyncio
async def test_receive_persistence_failure_invalidates_collector(monkeypatch):
    import asyncio,json
    from unittest.mock import AsyncMock,MagicMock
    from strategies.grid.execution.stream import receive_frames
    from aiohttp import WSMessage,WSMsgType
    socket=MagicMock();socket.receive=AsyncMock(return_value=WSMessage(WSMsgType.TEXT,json.dumps({'e':'ORDER_TRADE_UPDATE'}),None))
    def fail(event):raise RuntimeError('disk full')
    lost=[]
    async with receive_frames(socket,on_collect=fail,on_unavailable=lambda:lost.append(True)) as frame:
        with pytest.raises(RuntimeError,match='disk full'):await frame()
        assert not frame.connected() and lost

@pytest.mark.asyncio
async def test_service_starts_collection_before_any_reconnect_rest(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from strategies.grid.execution.main import ExecutorService
    order=[];connected=asyncio.Event()
    class Stream:
        startup_done=connected
        async def run_forever(self):
            order.append('collector')
            connected.set()
            await asyncio.Future()
    service=ExecutorService.__new__(ExecutorService)
    service.stream=Stream();service._waiting_for_operator=lambda:False
    async def forbidden():order.append('pre_socket_rest')
    service._on_reconnect=forbidden
    async def tick():
        assert connected.is_set()
        raise asyncio.CancelledError
    service.tick=tick
    with pytest.raises(asyncio.CancelledError):await service.run_forever()
    assert order==['collector']

@pytest.mark.asyncio
async def test_actual_disconnect_during_bootstrap_invalidates_visibility(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock,MagicMock
    from strategies.grid.execution import stream
    socket=MagicMock(close_code=1006)
    close=asyncio.Event()
    async def receive():
        await close.wait()
        return stream.aiohttp.WSMessage(stream.aiohttp.WSMsgType.CLOSED,None,None)
    socket.receive=receive
    session=MagicMock();session.ws_connect.return_value.__aenter__.return_value=socket
    factory=MagicMock();factory.return_value.__aenter__.return_value=session
    monkeypatch.setattr(stream.aiohttp,'ClientSession',factory)
    client=None
    async def reconnect():
        assert client.collecting
        close.set();await asyncio.sleep(0);await asyncio.sleep(0)
        assert not client.collecting and not client.ready
        raise RuntimeError('disconnected')
    disconnect=AsyncMock(side_effect=asyncio.CancelledError)
    exchange=SimpleNamespace(start_user_stream=AsyncMock(return_value='abc'))
    client=stream.UserStream(exchange,'live',AsyncMock(),reconnect,disconnect,AsyncMock())
    with pytest.raises(asyncio.CancelledError):await client.run_forever()
    assert client.startup_done.is_set()
    disconnect.assert_awaited_once()
