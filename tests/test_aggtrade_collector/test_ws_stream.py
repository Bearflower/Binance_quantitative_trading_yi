"""aggTrade WebSocket 增量流测试：解析、游标去重、缺口检测与 REST 补齐。"""
import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from services.aggtrade_collector import cli, repository as repo
from services.aggtrade_collector.config import load_config
from services.aggtrade_collector.ws_stream import (
    build_agg_trade_stream_url,
    parse_agg_trade_message,
)

HOUR = 3600 * 1000


def _ws_event(trade_id, t=1000, price="100"):
    return {
        "e": "aggTrade", "E": t, "s": "ETHUSDT", "a": trade_id,
        "p": price, "q": "1", "f": trade_id, "l": trade_id, "T": t, "m": False,
    }


class _FakeWs:
    """按顺序产出 WSMessage，结束后可选抛错模拟断线。"""

    def __init__(self, messages):
        self._messages = list(messages)
        self._closed = False

    async def receive(self):
        if not self._messages:
            await asyncio.sleep(5)
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, None, None)
        return self._messages.pop(0)

    async def close(self):
        self._closed = True


class _FakeSession:
    async def close(self):
        return None


def _factory(messages):
    async def factory(url, heartbeat):
        return _FakeSession(), _FakeWs(messages)
    return factory


def _text(payload):
    return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(payload), None)


def _cfg(tmp_path, **overrides):
    cfg = load_config(base_dir=str(tmp_path))
    return replace(cfg, **overrides)


def _seed(conn, ids, *, base_time=1_000_000):
    trades = [{
        "agg_trade_id": i, "symbol": "ETHUSDT", "price": str(100 + i),
        "quantity": "1", "first_trade_id": i, "last_trade_id": i,
        "trade_time_ms": base_time + i * 1000, "is_buyer_maker": 0,
        "received_at_ms": base_time,
    } for i in ids]
    with conn:
        repo.upsert_agg_trades(conn, trades)


def test_parse_raw_and_combined_messages_and_reject_invalid():
    received = 123
    raw = parse_agg_trade_message(_ws_event(7, 5000), "ETHUSDT", received)
    assert raw["agg_trade_id"] == 7
    assert raw["received_at_ms"] == 123
    assert raw["price"] == "100"
    combined = parse_agg_trade_message(
        {"stream": "ethusdt@aggTrade", "data": _ws_event(8)}, "ETHUSDT", received)
    assert combined["agg_trade_id"] == 8
    assert parse_agg_trade_message(_ws_event(9), "BTCUSDT", received) is None
    assert parse_agg_trade_message({"e": "kline"}, "ETHUSDT", received) is None
    assert parse_agg_trade_message([], "ETHUSDT", received) is None
    bad = _ws_event(10)
    bad["p"] = ""
    assert parse_agg_trade_message(bad, "ETHUSDT", received) is None


def test_build_stream_url(tmp_path):
    cfg = _cfg(tmp_path)
    assert build_agg_trade_stream_url(cfg) == \
        "wss://fstream.binance.com/market/ws/ethusdt@aggTrade"


async def test_consume_ws_commits_trades_dedupes_and_materializes(tmp_path):
    cfg = _cfg(tmp_path)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])
    messages = [
        _text(_ws_event(2, 1_002_000)),
        _text(_ws_event(2, 1_002_000)),      # 重复帧被忽略
        _text(_ws_event(3, 1_003_000)),
        _text(_ws_event(999, 1_004_000)),    # 缺口 → 返回 gap
    ]
    try:
        reason = await cli._consume_ws_connection(
            cfg, conn, ws_factory=_factory(messages))
        assert reason == "gap"
        ids = [r[0] for r in conn.execute(
            "SELECT agg_trade_id FROM agg_trades ORDER BY agg_trade_id")]
        assert ids == [1, 2, 3]
        # 退出前已提交缓冲并物化已关闭秒
        with conn:
            repo.materialize_closed_seconds(conn, cfg.symbol, int(time.time() * 1000))
        rows = conn.execute(
            "SELECT COUNT(*) FROM price_samples_1s WHERE sample_ms=1003000").fetchone()[0]
        assert rows == 1
    finally:
        conn.close()


async def test_consume_ws_stops_on_error_frame_and_keeps_buffered(tmp_path):
    cfg = _cfg(tmp_path)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])
    messages = [
        _text(_ws_event(2, 1_002_000)),
        aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, None, None),
    ]
    try:
        reason = await cli._consume_ws_connection(
            cfg, conn, ws_factory=_factory(messages))
        assert reason == "disconnected"
        assert conn.execute("SELECT COUNT(*) FROM agg_trades").fetchone()[0] == 2
    finally:
        conn.close()


async def test_consume_ws_detects_silent_stall(tmp_path):
    """连接存活但长时间无任何数据帧 → 返回 stalled 触发 REST 补齐与重连。"""
    cfg = _cfg(tmp_path, ws_receive_timeout_seconds=0.005,
               ws_stall_timeout_seconds=0.02)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])

    class _IdleWs(_FakeWs):
        async def receive(self):
            await asyncio.sleep(5)

    async def factory(url, heartbeat):
        return _FakeSession(), _IdleWs([])

    try:
        reason = await cli._consume_ws_connection(cfg, conn, ws_factory=factory)
        assert reason == "stalled"
    finally:
        conn.close()


async def test_on_connected_gap_fill_closes_race_window(tmp_path):
    """先连 WS 再补缺口：已缓存的重复帧被跳过，后续新帧连续不触发 gap。"""
    cfg = _cfg(tmp_path)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])
    messages = [_text(_ws_event(2, 1_002_000)), _text(_ws_event(3, 1_003_000))]
    calls = {"gap": 0, "checks": 0}

    async def on_connected():
        calls["gap"] += 1
        _seed(conn, [2])  # 模拟 REST 补齐到 2，WS 缓存里还有重复的 2

    def should_stop():
        calls["checks"] += 1
        return calls["checks"] > 2

    try:
        reason = await cli._consume_ws_connection(
            cfg, conn, ws_factory=_factory(messages),
            should_stop=should_stop, on_connected=on_connected)
        assert reason == "stopped"
        assert calls["gap"] == 1
        ids = [r[0] for r in conn.execute(
            "SELECT agg_trade_id FROM agg_trades ORDER BY agg_trade_id")]
        assert ids == [1, 2, 3]
    finally:
        conn.close()


def test_parse_live_market_message_with_extra_fields():
    """/market/ws 实测消息带 nq/st 额外字段，仍须正常归一化。"""
    live = {
        "e": "aggTrade", "E": 1798598821616, "a": 3236067869, "s": "ETHUSDT",
        "p": "1539.29", "q": "0.690", "nq": "0.690", "f": 9330730785,
        "l": 9330730785, "T": 1798598821465, "m": False, "st": 1,
    }
    trade = parse_agg_trade_message(live, "ETHUSDT", 999)
    assert trade["agg_trade_id"] == 3236067869
    assert trade["price"] == "1539.29"
    assert trade["trade_time_ms"] == 1798598821465


async def test_consume_ws_stops_when_should_stop(tmp_path):
    cfg = _cfg(tmp_path, ws_receive_timeout_seconds=0.01)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])

    class _IdleWs(_FakeWs):
        async def receive(self):
            await asyncio.sleep(5)

    async def factory(url, heartbeat):
        return _FakeSession(), _IdleWs([])

    flag = {"stop": False}

    async def stopper():
        await asyncio.sleep(0.02)
        flag["stop"] = True

    task = asyncio.create_task(stopper())
    try:
        reason = await cli._consume_ws_connection(
            cfg, conn, ws_factory=factory, should_stop=lambda: flag["stop"])
        assert reason == "stopped"
        await task
    finally:
        conn.close()


async def _start_fake_rest_server(rows):
    async def handler(request):
        q = request.query
        limit = int(q.get("limit", "1000"))
        if "fromId" in q:
            body = [r for r in rows if r["a"] >= int(q["fromId"])][:limit]
        else:
            start, end = int(q["startTime"]), int(q["endTime"])
            body = [r for r in rows if start <= r["T"] <= end][:limit]
        return web.json_response(body)

    app = web.Application()
    app.router.add_get("/fapi/v1/aggTrades", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, port


async def test_gap_fill_uses_rest_cursor_and_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path, page_sleep_min_seconds=0.0, page_sleep_max_seconds=0.0)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    rows = [{"a": i, "p": str(100 + i), "q": "1", "f": i, "l": i,
             "T": 1_000_000 + i * 1000, "m": False} for i in range(1, 6)]
    runner, port = await _start_fake_rest_server(rows)
    try:
        _seed(conn, [1, 2])
        c = replace(cfg, base_url=f"http://127.0.0.1:{port}")
        total = await cli._fill_incremental_from_cursor(
            c, conn, int(time.time() * 1000))
        assert total == 3
        ids = [r[0] for r in conn.execute(
            "SELECT agg_trade_id FROM agg_trades ORDER BY agg_trade_id")]
        assert ids == [1, 2, 3, 4, 5]
        # 再次补齐：游标行重复但幂等零新增
        assert await cli._fill_incremental_from_cursor(
            c, conn, int(time.time() * 1000)) == 0
    finally:
        conn.close()
        await runner.cleanup()


async def test_stream_daemon_gap_fill_runs_before_ws_and_retries_on_error(tmp_path, monkeypatch):
    """断连后每轮先 REST 补齐再重连；连接成功后退避重置，停止条件结束循环。"""
    cfg = _cfg(tmp_path, ws_reconnect_initial_seconds=0.01,
               ws_reconnect_max_seconds=0.02)
    conn = repo.open_db(cfg.db_path, cfg.busy_timeout_ms)
    _seed(conn, [1])
    conn.close()

    events = {"fill": 0, "consume": 0}
    state = {"fail_first": True, "rounds": 0}

    async def fake_fill(cfg_, conn_, until_ms_):
        events["fill"] += 1
        return 0

    async def fake_consume(cfg_, conn_, *, ws_factory=None, should_stop=None,
                           on_connected=None):
        events["consume"] += 1
        state["rounds"] += 1
        if state["fail_first"]:
            state["fail_first"] = False
            raise aiohttp.ClientError("ws connect failed")
        if on_connected is not None:
            await on_connected()
        return "disconnected"

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(cli, "_fill_incremental_from_cursor", fake_fill)
    monkeypatch.setattr(cli, "_consume_ws_connection", fake_consume)
    monkeypatch.setattr(cli, "cmd_cleanup", lambda _cfg: {})
    monkeypatch.setattr(cli, "_cleanup_with_conn", lambda _cfg, _conn: {})

    await cli._run_stream_daemon(
        cfg, sleep=fake_sleep, should_stop=lambda: state["rounds"] >= 3)
    # 首轮建连失败不触发缺口补齐；后两轮建连后才执行 REST 补齐
    assert events == {"fill": 2, "consume": 3}


async def test_stream_daemon_seeds_and_stops_after_stop(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, ws_reconnect_initial_seconds=0.01)
    calls = {"seed": 0, "cleanup": 0}

    async def fake_seed(_cfg):
        calls["seed"] += 1

    async def fake_fill(cfg_, conn_, until_ms_):
        return 0

    async def fake_consume(cfg_, conn_, *, ws_factory=None, should_stop=None,
                           on_connected=None):
        return "stopped"

    monkeypatch.setattr(cli, "_ensure_seeded", fake_seed)
    monkeypatch.setattr(cli, "_fill_incremental_from_cursor", fake_fill)
    monkeypatch.setattr(cli, "_consume_ws_connection", fake_consume)
    monkeypatch.setattr(cli, "_cleanup_with_conn",
                        lambda _cfg, _conn: calls.__setitem__("cleanup", calls["cleanup"] + 1))
    await cli._run_stream_daemon(cfg, sleep=_noop_sleep, should_stop=lambda: False)
    assert calls == {"seed": 1, "cleanup": 1}


async def _noop_sleep(_):
    return None
