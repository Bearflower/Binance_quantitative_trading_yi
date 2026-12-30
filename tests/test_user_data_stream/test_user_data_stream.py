"""User Data Stream 单实例采集器测试：配置、解析、存储、客户端与常驻循环。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest
from aiohttp import web

from services.user_data_stream import cli, events, service, store
from services.user_data_stream.client import (
    UserDataRestClient,
    UserDataRestError,
    build_ws_url,
)
from services.user_data_stream.config import load_config


def _cfg(tmp_path, **overrides):
    cfg = load_config(base_dir=str(tmp_path), require_credentials=False)
    cfg = replace(cfg, api_key="test-key", api_secret="test-secret",
                  db_path=tmp_path / "user_stream.sqlite")
    return replace(cfg, **overrides)


def _event(e="ORDER_TRADE_UPDATE", E=1700000000000, **extra):
    payload = {"e": e, "E": E, "T": E}
    payload.update(extra)
    return payload


def _order_event(order_id=1, trade_id=10, status="FILLED", E=1700000000000):
    return _event(
        "ORDER_TRADE_UPDATE", E,
        o={"s": "ETHUSDT", "i": order_id, "t": trade_id, "c": "cid-1",
           "T": E + 5, "X": status, "x": "TRADE"})


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def test_config_defaults_and_paths(tmp_path):
    cfg = load_config(base_dir=str(tmp_path), require_credentials=False)
    assert cfg.account_mode == "classic"
    assert cfg.listen_key_path == "/fapi/v1/listenKey"
    assert cfg.account_snapshot_path == "/fapi/v3/account"
    assert cfg.ws_path_prefix == "/private/ws"
    assert cfg.db_path == (tmp_path / "data/user_stream/user_stream.sqlite").resolve()


def test_config_requires_credentials(monkeypatch):
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    with pytest.raises(ValueError):
        load_config(require_credentials=True)


def test_config_account_mode_env_resolution_and_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("BINANCE_ACCOUNT_MODE", "pm")
    cfg = load_config(base_dir=str(tmp_path), require_credentials=False)
    assert cfg.account_mode == "pm"
    assert cfg.listen_key_path == "/papi/v1/listenKey"
    assert cfg.ws_path_prefix == "/pm/ws"
    monkeypatch.setenv("BINANCE_USE_PM", "false")
    with pytest.raises(ValueError):
        load_config(base_dir=str(tmp_path), require_credentials=False)


def test_shared_budget_listen_key_weight_is_one():
    from shared import egress_budget
    for path in ("/fapi/v1/listenKey", "/papi/v1/listenKey"):
        assert egress_budget.weight("listenKey", endpoint=path) == 1


def test_build_ws_url_rejects_malformed_key(tmp_path):
    cfg = _cfg(tmp_path)
    assert build_ws_url(cfg, "abcdefgh123") == \
        "wss://fstream.binance.com/private/ws/abcdefgh123"
    with pytest.raises(ValueError):
        build_ws_url(cfg, "bad key/../")


# ---------------------------------------------------------------------------
# 事件解析与存储
# ---------------------------------------------------------------------------

def test_parse_order_trade_update_fields():
    parsed = events.parse_event(_order_event(order_id=7, trade_id=99), "default", 1234)
    assert parsed["event_type"] == "ORDER_TRADE_UPDATE"
    assert parsed["symbol"] == "ETHUSDT"
    assert parsed["order_id"] == 7
    assert parsed["trade_id"] == 99
    assert parsed["client_order_id"] == "cid-1"
    assert parsed["event_time_ms"] == 1700000000000
    assert parsed["transaction_time_ms"] == 1700000000005
    assert parsed["dedupe_key"].startswith("ORDER_TRADE_UPDATE:")


def test_parse_account_update_and_invalid_events():
    parsed = events.parse_event(
        {"e": "ACCOUNT_UPDATE", "E": 1700000001000, "T": 1700000001001, "a": {}},
        "default", 2000)
    assert parsed["event_type"] == "ACCOUNT_UPDATE"
    assert parsed["symbol"] is None
    assert events.parse_event(None, "default", 1) is None
    assert events.parse_event({}, "default", 1) is None
    assert events.parse_event({"e": "X", "E": 0}, "default", 1) is None
    assert events.parse_event({"e": "X", "E": 1}, "", 1) is None


def test_store_idempotent_insert_and_watermark(tmp_path):
    cfg = _cfg(tmp_path)
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    try:
        raw = _order_event(E=1700000002000)
        first = events.parse_event(raw, "default", 5000)
        assert store.insert_stream_event(conn, first) is True
        # 完全相同的重放事件被幂等忽略
        replay = events.parse_event(raw, "default", 6000)
        assert store.insert_stream_event(conn, replay) is False
        assert conn.execute("SELECT COUNT(*) FROM stream_events").fetchone()[0] == 1
        # 更早的事件不会回退水位
        earlier = events.parse_event(_order_event(E=1700000001000), "default", 7000)
        assert store.insert_stream_event(conn, earlier) is True
        state = store.read_state(conn, "default")
        assert state["last_event_time_ms"] == 1700000002000
        # 收到更早事件时水位时间不回退，但最后收流时间推进到本次接收
        assert state["last_event_received_at_ms"] == 7000
    finally:
        conn.close()


def test_store_connection_recovery_and_cleanup(tmp_path):
    cfg = _cfg(tmp_path)
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    try:
        cid = store.record_connection_start(conn, "default", "fp", 1000)
        store.update_connection_events(conn, cid, 3, 1100)
        assert store.recover_open_connections(conn, "default", 2000) == 1
        assert store.recover_open_connections(conn, "default", 3000) == 0
        row = conn.execute("SELECT * FROM stream_connections WHERE id=?", (cid,)).fetchone()
        assert row["disconnected_at_ms"] == 2000
        assert row["disconnect_reason"] == "process_restart"
        assert row["gap_requires_reconcile"] == 1
        assert row["events_received"] == 3
        # 事件保留期清理
        old = events.parse_event(_order_event(E=1000), "default", 1000)
        new = events.parse_event(_order_event(E=2000, order_id=2), "default", 5000)
        store.insert_stream_event(conn, old)
        store.insert_stream_event(conn, new)
        deleted = store.cleanup_old_events(conn, "default", retention_hours=0.0001,
                                           now_ms=5000 + 3600 * 1000)
        assert deleted == 2
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# REST 客户端
# ---------------------------------------------------------------------------

async def _start_fake_rest(state):
    async def listen_key(request):
        if state.get("fail_create"):
            return web.json_response({"code": -2015, "msg": "Invalid API-key"}, status=401)
        if request.method == "POST":
            state["posts"] += 1
            key = state.get("next_key", "listen-key-123456")
            return web.json_response({"listenKey": key})
        if request.method == "PUT":
            state["puts"] += 1
            if state.get("fail_keepalive"):
                return web.json_response({"code": -1003, "msg": "Too many requests"}, status=429)
            return web.json_response(state.get("keepalive_body", {}))
        return web.json_response({}, status=405)

    async def account(request):
        state["account_calls"] += 1
        state["last_account_query"] = dict(request.query)
        state["last_api_key"] = request.headers.get("X-MBX-APIKEY")
        return web.json_response({"totalWalletBalance": "1000"})

    async def positions(request):
        state["position_calls"] += 1
        return web.json_response([{"symbol": "ETHUSDT", "positionAmt": "0"}])

    app = web.Application()
    app.router.add_route("*", "/fapi/v1/listenKey", listen_key)
    app.router.add_get("/fapi/v3/account", account)
    app.router.add_get("/fapi/v2/positionRisk", positions)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"http://127.0.0.1:{port}"


def _rest_state():
    return {"posts": 0, "puts": 0, "account_calls": 0, "position_calls": 0}


async def test_client_listen_key_lifecycle_snapshot_and_whitelist(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=True)
    try:
        async with UserDataRestClient(cfg) as client:
            key = await client.create_listen_key()
            assert key == "listen-key-123456"
            # 空对象续期视为成功（经典账户常见响应）
            assert await client.keepalive_listen_key(key) == key
            state["keepalive_body"] = {"listenKey": key}
            assert await client.keepalive_listen_key(key) == key
            state["keepalive_body"] = {"listenKey": "different-key-999"}
            with pytest.raises(UserDataRestError):
                await client.keepalive_listen_key(key)
            snapshot = await client.fetch_account_snapshot()
            assert snapshot["account"]["totalWalletBalance"] == "1000"
            assert snapshot["positions"][0]["symbol"] == "ETHUSDT"  # type: ignore[index]
            assert state["last_api_key"] == "test-key"
            query = state["last_account_query"]
            assert int(query["timestamp"]) > 0
            assert int(query["recvWindow"]) == 5000
            assert len(query["signature"]) == 64
            # 非白名单交易写接口在发出前即 fail-closed
            with pytest.raises(PermissionError):
                await client._request("POST", "/fapi/v1/order")
    finally:
        await runner.cleanup()


async def test_client_errors_and_keepalive_missing_key(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base)
    try:
        async with UserDataRestClient(cfg) as client:
            state["fail_create"] = True
            with pytest.raises(UserDataRestError):
                await client.create_listen_key()
            state["fail_create"] = False
            state["fail_keepalive"] = True
            with pytest.raises(UserDataRestError):
                await client.keepalive_listen_key("listen-key-123456")
            state["fail_keepalive"] = False
            state["keepalive_body"] = {}
            assert await client.keepalive_listen_key(
                "listen-key-123456") == "listen-key-123456"
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# 常驻服务
# ---------------------------------------------------------------------------

class _FakeWs:
    def __init__(self, actions):
        self._actions = list(actions)
        self.closed = False

    async def receive(self):
        if not self._actions:
            await asyncio.sleep(5)
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, None, None)
        action = self._actions.pop(0)
        if callable(action):
            action = action()
        if action == "timeout":
            raise asyncio.TimeoutError()
        if isinstance(action, str):
            return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, action, None)
        return action

    async def close(self):
        self.closed = True


class _FakeSession:
    closed = False

    async def close(self):
        self.closed = True


def _ws_factory(actions_or_factory):
    calls = {"n": 0, "urls": []}

    async def factory(url, heartbeat):
        calls["n"] += 1
        calls["urls"].append(url)
        actions = actions_or_factory(calls["n"]) if callable(actions_or_factory) else actions_or_factory
        return _FakeSession(), _FakeWs(actions)

    return factory, calls


async def test_daemon_persists_events_marks_connection_and_health(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=False,
               receive_timeout_seconds=0.01, heartbeat_interval_seconds=0.001)
    stop = {"flag": False}

    order1 = json.dumps(_order_event(order_id=11, trade_id=101))
    order2 = json.dumps(_order_event(order_id=12, trade_id=102))

    def final_action():
        stop["flag"] = True
        return order2

    factory, calls = _ws_factory([order1, order1, final_action])

    async def sleep(_):
        stop["flag"] = True

    try:
        await service.run_daemon(
            cfg, ws_factory=factory, sleep=sleep,
            should_stop=lambda: stop["flag"])
        assert state["posts"] == 1
        assert calls["urls"][0].endswith("/private/ws/listen-key-123456")
        conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
        try:
            count = conn.execute("SELECT COUNT(*) FROM stream_events").fetchone()[0]
            assert count == 2  # 重复帧被幂等去重
            conn_row = conn.execute(
                "SELECT * FROM stream_connections ORDER BY id LIMIT 1").fetchone()
            assert conn_row["disconnect_reason"] == "shutdown"
            assert conn_row["gap_requires_reconcile"] == 1
            assert conn_row["events_received"] == 2
            health = store.read_health(conn, "default")
            assert health["ws_connected"] == 0
        finally:
            conn.close()
    finally:
        await runner.cleanup()


async def test_daemon_keepalive_and_listen_key_expired_reconnect(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=False,
               keepalive_interval_seconds=10.0, lease_seconds=100.0,
               receive_timeout_seconds=0.01, reconnect_initial_seconds=0.01,
               reconnect_max_seconds=0.02,
               heartbeat_interval_seconds=0.01)
    clock_state = {"now": 1000.0}
    stop = {"flag": False}
    round_no = {"n": 0}

    def advance_to(value):
        def action():
            clock_state["now"] = value
            return "timeout"
        return action

    expired = json.dumps({"e": "listenKeyExpired", "E": 1700000000000})

    def stop_action():
        stop["flag"] = True
        return "timeout"

    def actions_for(round_idx):
        if round_idx == 1:
            # 第一轮：空闲推进到 keepalive 时间触发 PUT，随后收到过期事件断开
            return [advance_to(1011.0), advance_to(1012.0), expired]
        # 第二轮：收到一帧超时后停止
        return [stop_action]

    factory, calls = _ws_factory(actions_for)

    async def sleep(_):
        round_no["n"] += 1
        if round_no["n"] >= 2:
            stop["flag"] = True

    try:
        await service.run_daemon(
            cfg, ws_factory=factory, sleep=sleep,
            should_stop=lambda: stop["flag"], clock=lambda: clock_state["now"])
        # keepalive 已调用一次，过期后重连并重新创建 listenKey
        assert state["puts"] >= 1
        assert state["posts"] >= 2
        assert calls["n"] >= 2
        conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
        try:
            # listenKeyExpired 事件本身也落库
            types = [r[0] for r in conn.execute(
                "SELECT event_type FROM stream_events ORDER BY event_id")]
            assert "listenKeyExpired" in types
            reasons = [r[0] for r in conn.execute(
                "SELECT disconnect_reason FROM stream_connections "
                "WHERE disconnect_reason IS NOT NULL ORDER BY id")]
            assert any("ConnectionLost" in r or "listenKeyExpired" in r for r in reasons)
            st = store.read_state(conn, "default")
            assert st["last_listen_key_renewed_at_ms"] is not None
        finally:
            conn.close()
    finally:
        await runner.cleanup()


async def test_daemon_lease_deadline_triggers_reconnect(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=False,
               keepalive_interval_seconds=50.0, lease_seconds=60.0,
               receive_timeout_seconds=0.01, reconnect_initial_seconds=0.01,
               reconnect_max_seconds=0.02)
    clock_state = {"now": 1000.0}
    stop = {"flag": False}

    def jump_lease():
        clock_state["now"] = 1061.0
        return "timeout"

    def actions_for(round_idx):
        if round_idx == 1:
            return [jump_lease]
        stop["flag"] = True
        return ["timeout"]

    factory, calls = _ws_factory(actions_for)

    async def sleep(_):
        return None

    try:
        await service.run_daemon(
            cfg, ws_factory=factory, sleep=sleep,
            should_stop=lambda: stop["flag"], clock=lambda: clock_state["now"])
        assert state["posts"] >= 2
        conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
        try:
            reasons = [r[0] for r in conn.execute(
                "SELECT disconnect_reason FROM stream_connections "
                "WHERE disconnect_reason IS NOT NULL")]
            assert "_ConnectionLost" in reasons
        finally:
            conn.close()
    finally:
        await runner.cleanup()


async def test_daemon_backoff_when_listen_key_creation_fails(tmp_path):
    state = _rest_state()
    state["fail_create"] = True
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=False,
               reconnect_initial_seconds=0.01, reconnect_max_seconds=0.02)
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= 3:
            stop["flag"] = True

    stop = {"flag": False}
    try:
        await service.run_daemon(
            cfg, ws_factory=_ws_factory([])[0], sleep=sleep,
            should_stop=lambda: stop["flag"])
        assert state["posts"] == 0
        assert sleeps[:2] == [0.01, 0.02]
        conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
        try:
            st = store.read_state(conn, "default")
            assert st["consecutive_failures"] >= 2
            assert st["ws_connected"] == 0
        finally:
            conn.close()
    finally:
        await runner.cleanup()


async def test_snapshot_capture_success_and_failure(tmp_path):
    state = _rest_state()
    runner, base = await _start_fake_rest(state)
    cfg = _cfg(tmp_path, rest_base_url=base, snapshot_enabled=True)
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    try:
        async with UserDataRestClient(cfg) as client:
            await service._capture_snapshot(client, conn, cfg, "startup")
            await service._capture_snapshot(client, conn, cfg, "reconnect")
        snapshots = conn.execute(
            "SELECT snapshot_kind, payload_sha256 FROM account_snapshots ORDER BY id").fetchall()
        assert [r[0] for r in snapshots] == ["startup", "reconnect"]
        parsed = json.loads(conn.execute(
            "SELECT payload_json FROM account_snapshots LIMIT 1").fetchone()[0])
        assert parsed["account"]["totalWalletBalance"] == "1000"
        assert state["account_calls"] == 2
        # 失败路径只记录错误状态，不抛异常
        bad_cfg = replace(cfg, rest_base_url="http://127.0.0.1:1")
        async with UserDataRestClient(bad_cfg) as client:
            await service._capture_snapshot(client, conn, bad_cfg, "reconnect")
        st = store.read_state(conn, "default")
        assert st["last_snapshot_error"].startswith("reconnect:")
    finally:
        conn.close()
        await runner.cleanup()


def test_instance_lock_prevents_second_instance(tmp_path):
    cfg = _cfg(tmp_path)
    fd = service.acquire_instance_lock(cfg.db_path)
    try:
        with pytest.raises(RuntimeError):
            service.acquire_instance_lock(cfg.db_path)
    finally:
        import os
        os.close(fd)
    fd2 = service.acquire_instance_lock(cfg.db_path)
    import os
    os.close(fd2)


def test_health_cli_requires_fresh_connected_heartbeat(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("USER_DATA_DB_PATH", str(cfg.db_path))
    monkeypatch.setenv("USER_DATA_BASE_DIR", str(tmp_path))
    conn = store.open_store(cfg.db_path, cfg.busy_timeout_ms)
    try:
        assert cli.main(["health"]) == 1  # 无心跳
        store.update_heartbeat(conn, "default", service.now_ms(), True, detail="streaming")
        assert cli.main(["health"]) == 0
        assert cli.main(["stats"]) == 0
        # 只读连接不会篡改 schema/WAL，可以并发读取
        ro = store.open_store_readonly(cfg.db_path, cfg.busy_timeout_ms)
        try:
            assert store.read_health(ro, "default")["ws_connected"] == 1
        finally:
            ro.close()
        # 断线状态 → 不健康
        store.update_heartbeat(conn, "default", service.now_ms(), False, detail="lost")
        assert cli.main(["health"]) == 1
        # 心跳过期 → 不健康
        store.update_heartbeat(conn, "default", service.now_ms() - 10 * 60 * 1000, True)
        assert cli.main(["health"]) == 1
        assert cli.main(["init-db"]) == 0
    finally:
        conn.close()


async def test_health_cli_missing_db(tmp_path, monkeypatch):
    monkeypatch.setenv("USER_DATA_DB_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("USER_DATA_BASE_DIR", str(tmp_path))
    assert cli.main(["health"]) == 1
    assert cli.main(["stats"]) == 1
