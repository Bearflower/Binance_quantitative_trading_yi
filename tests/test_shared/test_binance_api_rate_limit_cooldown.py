"""测试 shared/binance_api.py 进程级限流冷却加固

覆盖规格（用户已确认）：
1. HTTP 429 + Retry-After: 120 → 冷却 120 秒
2. HTTP 429 无 Retry-After → 兜底配置值（默认 60 秒）
3. HTTP 200 且响应体 code=-1003 → 触发冷却
4. 冷却期内后续请求会被等待/阻塞（注入 fake clock，不真实 sleep）
5. 冷却结束后请求正常发出
6. 非限流错误（如 -2011 订单不存在）不受影响，仍走原有异常上抛语义
7. 配置缺失时回落默认 60 秒（通过 _default_cooldown_seconds 单独测）

所有测试不发起真实网络请求：_request_once 用 AsyncMock 伪造 aiohttp 响应；
GlobalRateLimitCooldown 注入可递增的 fake monotonic 时钟；asyncio.sleep 被
monkeypatch 为记录入参后立即返回，避免真实等待。
"""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared import binance_api as api_mod
from shared import api_retry_config
from shared.binance_api import (
    _default_cooldown_seconds,
    _parse_retry_after,
    _RATE_LIMIT_ERROR_CODE,
    _RATE_LIMIT_HTTP_STATUSES,
    BinanceAPIError,
    BinanceClient,
    GlobalRateLimitCooldown,
)


# ============================================================
# 工具：fake monotonic 时钟 + 假 asyncio.sleep
# ============================================================

def _make_fake_clock(start: float = 1000.0):
    """可递增的 fake monotonic。

    返回 (clock_fn, advance_fn, state_dict)：
    - clock_fn()：返回当前时刻；
    - advance_fn(seconds)：手动推进时钟；
    - state_dict={'now': float}：共享状态，可传给 _CapturedSleep 让 sleep 自动推进。
    """
    fake = {"now": start}

    def clock():
        return fake["now"]

    def advance(seconds: float):
        fake["now"] += float(seconds)

    return clock, advance, fake


class _CapturedSleep:
    """替换 asyncio.sleep，仅记录入参（不真实等待）。

    可选传一个 fake_clock dict（{'now': float}），每次 sleep 后自动推进
    时钟秒数——让 GlobalRateLimitCooldown.wait_if_needed 的 while 循环
    能自然退出（生产里真实 asyncio.sleep 会让系统 monotonic 前进）。
    """

    def __init__(self, clock=None):
        self.calls: list[float] = []
        self.clock = clock

    async def __call__(self, seconds: float):
        self.calls.append(float(seconds))
        if self.clock is not None:
            self.clock["now"] += float(seconds)


def _make_client_with_injected_cooldown(monkeypatch, cooldown: GlobalRateLimitCooldown) -> BinanceClient:
    """构建测试客户端并将模块级单例 _global_cooldown 替换为注入版本。"""
    monkeypatch.setattr(api_mod, "_global_cooldown", cooldown)
    return BinanceClient(
        api_key="test_api_key_123456",
        api_secret="test_api_secret_123456",
        testnet=True,
    )


def _fake_aiohttp_response(status: int, headers=None, json_body=None, raise_json=None):
    """伪造 aiohttp ClientResponse（使用 AsyncMock，支持 async with 上下文）。

    - raise_json: 若提供则调用 response.json() 时抛出（用于模拟非 JSON 响应体）。
    - json_body=None 且 raise_json=None 时，response.json() 返回 {}。
    """
    headers = dict(headers) if headers else {}

    response = AsyncMock()
    response.status = status
    response.reason = f"HTTP {status}"
    response.content_type = "application/json"
    response.headers = headers

    async def json_impl():
        if raise_json is not None:
            raise raise_json
        return json_body if json_body is not None else {}

    response.json = json_impl
    return response


class _AwaitableAsyncContext:
    """让一个对象同时支持 `await` 和 `async with`（aiohttp 的 coroutine 返回值风格）。"""

    def __init__(self, value):
        self._value = value

    def __await__(self):
        async def _coro():
            return self._value
        return _coro().__await__()

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, exc_type, exc, tb):
        return None


def _bind_session_request(session, response):
    """把 session.request 绑成普通 Mock，调用立即返回一个同时 awaitable + async-context 的值。

    原因：aiohttp.ClientSession.request 返回的对象**同时**是 coroutine 又是 async context manager，
    Python 3.9 的 async with 不会自动 await coroutine，而是直接对返回值做 __aenter__，因此 Mock
    不能返回 coroutine（AsyncMock 会自动包装 coroutine），必须让调用立即得到 context manager。
    """
    session.request = MagicMock(return_value=_AwaitableAsyncContext(response))
    session.close = AsyncMock(return_value=None)
    session.closed = False


# ============================================================
# 1. GlobalRateLimitCooldown 本身的单元测试（纯逻辑，无需 HTTP）
# ============================================================

class TestGlobalRateLimitCooldown:
    """GlobalRateLimitCooldown：注入 fake clock + 替换 asyncio.sleep 后验证行为。"""

    @pytest.mark.asyncio
    async def test_set_cooldown_basic(self):
        """基本设置：当前时间 100，设 120 秒冷却，deadline 应为 220。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(120)
        assert cd._deadline == pytest.approx(220.0)

    @pytest.mark.asyncio
    async def test_set_cooldown_non_decreasing(self):
        """并发竞态：新值 < 旧值时不应缩短冷却时间。"""
        clock, advance, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(200)  # deadline = 300
        advance(10)
        await cd.set_cooldown(50)   # 110 + 50 = 160 < 300，应该保持 300
        assert cd._deadline == pytest.approx(300.0)

    @pytest.mark.asyncio
    async def test_set_cooldown_negative_or_zero_is_ignored(self):
        """<=0 秒的冷却被忽略，不会误解封。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(-1)
        assert cd._deadline is None
        await cd.set_cooldown(0)
        assert cd._deadline is None

    @pytest.mark.asyncio
    async def test_wait_if_needed_records_sleep(self, monkeypatch):
        """冷却未到期时 await sleep；过期后立即返回。"""
        clock, advance, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(20)

        captured = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured)
        await cd.wait_if_needed()
        # 剩余 ~20 秒；假时钟没有前进，所以 sleep 应约为 20
        assert captured.calls == [pytest.approx(20.0, abs=0.01)]

        advance(25)  # 时钟推进到 125，冷却已过期
        captured.calls.clear()
        await cd.wait_if_needed()
        assert captured.calls == []


# ============================================================
# 2. _parse_retry_after / _default_cooldown_seconds：纯函数单元
# ============================================================

class TestHeaderHelpers:
    def test_parse_retry_after_integer(self):
        assert _parse_retry_after({"Retry-After": "120"}) == 120.0

    def test_parse_retry_after_float(self):
        assert _parse_retry_after({"Retry-After": "1.5"}) == 1.5

    def test_parse_retry_after_camelcase(self):
        """兼容小写 retry-after（部分代理会改写）。"""
        assert _parse_retry_after({"retry-after": "30"}) == 30.0

    def test_parse_retry_after_missing(self):
        assert _parse_retry_after({}) is None
        assert _parse_retry_after(None) is None

    def test_parse_retry_after_invalid(self):
        assert _parse_retry_after({"Retry-After": "abc"}) is None
        assert _parse_retry_after({"Retry-After": "-5"}) is None
        assert _parse_retry_after({"Retry-After": "0"}) is None

    def test_default_cooldown_fallback_on_missing_config(self, monkeypatch):
        """配置缺失/非法时回落 60 秒（硬编码默认值仅作最终兜底，非业务值）。"""
        monkeypatch.setattr(api_mod, "get_api_retry", lambda: {})
        assert _default_cooldown_seconds() == 60.0

    def test_default_cooldown_uses_config(self, monkeypatch):
        monkeypatch.setattr(api_mod, "get_api_retry", lambda: {
            "rate_limit_default_cooldown_seconds": 30,
        })
        assert _default_cooldown_seconds() == 30.0

    def test_default_cooldown_config_env_override(self, monkeypatch):
        """环境变量覆盖生效：配置 60 → 环境变量 10 → 最终 10。"""
        monkeypatch.setenv("API_RETRY_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS", "10")
        api_retry_config.reset_cache()
        try:
            assert _default_cooldown_seconds() == 10.0
        finally:
            os.environ.pop("API_RETRY_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS", None)
            api_retry_config.reset_cache()


def _patch_session(client: BinanceClient, response):
    """给 client 装上一个返回指定假响应的 session。

    BinanceClient._init_session 在生产里会写 self.session；这里直接用 AsyncMock
    替换 _init_session，让它同时完成 self.session 赋值并返回我们构造的假 session。
    """
    session = MagicMock()
    _bind_session_request(session, response)
    session.closed = False

    async def fake_init_session():
        client.session = session
        return session

    client._init_session = fake_init_session
    # rate_limiter.acquire 替换为 no-op，聚焦冷却逻辑
    client.rate_limiter.acquire = AsyncMock(return_value=None)
    return session


# ============================================================
# 3. _request_once 触发限流 → 设置冷却 → 仍抛 BinanceAPIError（保留异常语义）
# ============================================================

class TestRequestOnceRateLimit:
    """_request_once 收到限流响应时的行为（不真实 sleep）。"""

    @pytest.mark.asyncio
    async def test_http_429_with_retry_after_sets_cooldown(self, monkeypatch):
        """规格 1：HTTP 429 + Retry-After: 120 → 冷却 120 秒，仍抛 BinanceAPIError。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        captured_sleep = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured_sleep)

        response = _fake_aiohttp_response(
            429, headers={"Retry-After": "120"},
            json_body={"code": -1003, "msg": "Too Many Requests"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError) as exc:
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert exc.value.code == -1003
        assert cd._deadline == pytest.approx(220.0)
        await client.close()

    @pytest.mark.asyncio
    async def test_http_429_without_retry_after_uses_fallback(self, monkeypatch):
        """规格 2：HTTP 429 无 Retry-After → 用配置兜底（默认 60 秒）。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        response = _fake_aiohttp_response(
            429, headers={},
            json_body={"code": -1003, "msg": "Too Many Requests"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        # 默认兜底 60 秒
        assert cd._deadline == pytest.approx(160.0)
        await client.close()

    @pytest.mark.asyncio
    async def test_body_code_minus_1003_triggers_cooldown(self, monkeypatch):
        """规格 3：HTTP 200 + body code=-1003 → 仍设置冷却。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        response = _fake_aiohttp_response(
            200, headers={"Retry-After": "45"},
            json_body={"code": -1003, "msg": "Too Many Requests"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert cd._deadline == pytest.approx(145.0)
        await client.close()

    @pytest.mark.asyncio
    async def test_non_rate_limit_error_does_not_set_cooldown(self, monkeypatch):
        """规格 6：非限流错误（如 HTTP 400 / code=-2011）不触发冷却。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        response = _fake_aiohttp_response(
            200, headers={},
            json_body={"code": -2011, "msg": "Order does not exist"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert cd._deadline is None
        await client.close()

    @pytest.mark.asyncio
    async def test_http_418_im_teapot_is_rate_limit(self, monkeypatch):
        """HTTP 418（Binance IP Ban / 合规风控）也视为限流信号。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        # 418 下 JSON 解析会抛 ContentTypeError，我们已在 except 分支设置冷却；然后抛 BinanceAPIError(-9999)
        import aiohttp
        response = _fake_aiohttp_response(
            418, headers={"Retry-After": "300"},
            raise_json=aiohttp.ContentTypeError(
                request_info=MagicMock(), history=(), message="invalid", headers=None
            ),
        )
        _patch_session(client, response)

        # 418 下 JSON 解析会抛，我们已在 except 分支设置冷却；然后抛 BinanceAPIError(-9999)
        with pytest.raises(BinanceAPIError) as exc:
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert exc.value.code == -9999
        assert cd._deadline == pytest.approx(400.0)
        await client.close()


# ============================================================
# 4. 进程级等待：冷却期内所有新请求统一阻塞，结束后放行
# ============================================================

class TestRequestBeforeCooldownWait:
    """规格 4 / 5：请求发出前统一等待；冷却结束后放行。"""

    @pytest.mark.asyncio
    async def test_request_waits_during_cooldown(self, monkeypatch):
        """规格 4：冷却期内发请求 → sleep 剩余时长后才继续；HTTP 调用被真正执行。"""
        clock, advance, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        # 预先注入冷却：25 秒后到期
        await cd.set_cooldown(25)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        captured_sleep = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured_sleep)

        response = _fake_aiohttp_response(200, headers={}, json_body={"serverTime": 123})
        session = MagicMock()
        _bind_session_request(session, response)
        session.closed = False

        async def fake_init():
            client.session = session
            return session

        client._init_session = fake_init
        client.rate_limiter.acquire = AsyncMock(return_value=None)

        result = await client._request_once("GET", "/fapi/v1/time", None, False)
        # 验证：请求前等待了剩余的 ~25 秒
        assert captured_sleep.calls[0] == pytest.approx(25.0, abs=0.01)
        # HTTP 请求确实被执行了一次
        assert session.request.call_count == 1
        assert result == {"serverTime": 123}
        await client.close()

    @pytest.mark.asyncio
    async def test_request_after_cooldown_passes_through(self, monkeypatch):
        """规格 5：冷却已过期时，不等待，直接放行。"""
        clock, advance, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(10)
        advance(20)  # 冷却早已过期
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        captured_sleep = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured_sleep)

        response = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        session = MagicMock()
        _bind_session_request(session, response)
        session.closed = False

        async def fake_init():
            client.session = session
            return session

        client._init_session = fake_init
        client.rate_limiter.acquire = AsyncMock(return_value=None)

        result = await client._request_once("GET", "/fapi/v1/time", None, False)
        assert captured_sleep.calls == []  # 未发生任何等待
        assert result == {"ok": True}
        await client.close()


# ============================================================
# 5. 设计变更：风险降低类写请求豁免全局冷却
# ============================================================

class TestRiskReductionExemption:
    """风险降低类请求在冷却期内跳过进程级等待（交易安全优先）。"""

    async def _setup_with_cooling(self, monkeypatch):
        """预置一个 25 秒冷却、捕获 sleep，返回 client/session/cooldown。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(25)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        captured_sleep = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured_sleep)
        return client, captured_sleep, cd

    @pytest.mark.asyncio
    async def test_delete_is_exempt(self, monkeypatch):
        """DELETE 撤单：冷却期内不应 sleep，放行直接到 HTTP。"""
        client, captured_sleep, _ = await self._setup_with_cooling(monkeypatch)
        response = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        _patch_session(client, response)
        result = await client._request_once("DELETE", "/fapi/v1/order", None, True)
        assert captured_sleep.calls == []
        assert result == {"ok": True}
        await client.close()

    @pytest.mark.asyncio
    async def test_reduce_only_true_is_exempt(self, monkeypatch):
        """reduceOnly=True：豁免。"""
        client, captured_sleep, _ = await self._setup_with_cooling(monkeypatch)
        response = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        _patch_session(client, response)
        result = await client._request_once(
            "POST", "/fapi/v1/order",
            {"reduceOnly": True, "symbol": "BTCUSDT", "side": "SELL"},
            True,
        )
        assert captured_sleep.calls == []
        await client.close()

    @pytest.mark.asyncio
    async def test_close_position_string_true_is_exempt(self, monkeypatch):
        """closePosition='true'（字符串）：豁免。"""
        client, captured_sleep, _ = await self._setup_with_cooling(monkeypatch)
        response = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        _patch_session(client, response)
        result = await client._request_once(
            "POST", "/fapi/v1/order",
            {"closePosition": "true", "symbol": "BTCUSDT", "side": "BUY"},
            True,
        )
        assert captured_sleep.calls == []
        await client.close()

    @pytest.mark.asyncio
    async def test_normal_write_waits(self, monkeypatch):
        """普通开仓 POST 仍等待冷却（不豁免）。"""
        client, captured_sleep, _ = await self._setup_with_cooling(monkeypatch)
        response = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        _patch_session(client, response)
        result = await client._request_once(
            "POST", "/fapi/v1/order",
            {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET"},
            True,
        )
        assert len(captured_sleep.calls) >= 1
        assert captured_sleep.calls[0] == pytest.approx(25.0, abs=0.01)
        await client.close()


# ============================================================
# 6. S7 字符串错误码归一化 + S8 非法 Retry-After 兜底
# ============================================================

class TestEdgeCases:
    @pytest.mark.asyncio
    async def test_body_code_string_minus_1003_triggers_cooldown(self, monkeypatch):
        """响应体 code='-1003'（字符串）也应触发冷却——避免漏判。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        response = _fake_aiohttp_response(
            200, headers={"Retry-After": "45"},
            json_body={"code": "-1003", "msg": "Too Many Requests"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert cd._deadline == pytest.approx(145.0)
        await client.close()

    @pytest.mark.asyncio
    async def test_invalid_retry_after_falls_back_to_config(self, monkeypatch):
        """Retry-After='abc'（非法）时应走配置兜底（默认 60.0）。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        client = _make_client_with_injected_cooldown(monkeypatch, cd)
        monkeypatch.setattr(asyncio, "sleep", _CapturedSleep(clock=clock_state))

        response = _fake_aiohttp_response(
            429, headers={"Retry-After": "abc"},
            json_body={"code": -1003, "msg": "Too Many Requests"},
        )
        _patch_session(client, response)

        with pytest.raises(BinanceAPIError):
            await client._request_once("GET", "/fapi/v1/ping", None, True)
        assert cd._deadline == pytest.approx(160.0)  # 100 + 60 兜底
        await client.close()

    @pytest.mark.asyncio
    async def test_set_cooldown_rejects_none_inf_nan(self):
        """set_cooldown 对 None / inf / nan 入参应静默拒绝。"""
        import math as _math
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        await cd.set_cooldown(None)
        assert cd._deadline is None
        await cd.set_cooldown(_math.inf)
        assert cd._deadline is None
        await cd.set_cooldown(_math.nan)
        assert cd._deadline is None


# ============================================================
# 7. S4 睡后复检：sleep 期间 deadline 被并发延长会继续等待
# ============================================================

class TestWaitAfterCooldownExtended:
    """wait_if_needed 在首次 sleep 期间若 deadline 被进一步延长，应循环继续等待。"""

    @pytest.mark.asyncio
    async def test_loop_when_deadline_extended_during_sleep(self, monkeypatch):
        """第一次 sleep 20 秒后 deadline 被并发延长到 150，应再 sleep 30 秒。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        # 预置 20 秒冷却 → deadline 120
        await cd.set_cooldown(20)

        # 用受控的 fake sleep：每次 sleep 后把时钟推向 sleep 的点，再把 deadline 推到 150
        class _ExtendingSleep:
            def __init__(self, cooldown_ref: GlobalRateLimitCooldown, clock_ref):
                self.cooldown = cooldown_ref
                self.clock = clock_ref
                self.calls: list[float] = []
                self._second_hit = False

            async def __call__(self, seconds: float):
                self.calls.append(float(seconds))
                # 把时钟推进 seconds（模拟"睡眠过了"）
                self.clock["now"] += float(seconds)
                # 第一次 sleep 后，模拟并发协程又触发一次限流，把 deadline 延长到 150
                if not self._second_hit:
                    self._second_hit = True
                    self.cooldown._deadline = 150.0

        fake_clock_state = {"now": 100.0}
        cd._clock = lambda: fake_clock_state["now"]  # 覆盖成可控 dict 版本
        # 重新触发一次 set_cooldown 让 deadline=120（基于新 clock）
        cd._deadline = None
        await cd.set_cooldown(20)

        sleep_impl = _ExtendingSleep(cd, fake_clock_state)
        monkeypatch.setattr(asyncio, "sleep", sleep_impl)

        await cd.wait_if_needed()

        # 预期两次 sleep：第一次 ~20，第二次 ~30（因为 clock 已推进到 120、deadline 被改到 150）
        assert len(sleep_impl.calls) == 2
        assert sleep_impl.calls[0] == pytest.approx(20.0, abs=0.01)
        assert sleep_impl.calls[1] == pytest.approx(30.0, abs=0.01)


# ============================================================
# 8. 进程级共享：两个 BinanceClient 共用同一冷却单例
# ============================================================

class TestProcessWideSharing:
    """两个 BinanceClient 实例通过模块级 _global_cooldown 共享冷却。"""

    @pytest.mark.asyncio
    async def test_two_clients_share_cooldown(self, monkeypatch):
        """client A 触发冷却后，client B（共用模块单例）发请求也会等待。"""
        clock, _, clock_state = _make_fake_clock(100.0)
        cd = GlobalRateLimitCooldown(clock=clock)
        monkeypatch.setattr(api_mod, "_global_cooldown", cd)
        # 预先触发 30 秒冷却
        await cd.set_cooldown(30)

        captured_sleep = _CapturedSleep(clock=clock_state)
        monkeypatch.setattr(asyncio, "sleep", captured_sleep)

        # 两个独立 client
        client_a = BinanceClient(api_key="a" * 32, api_secret="a" * 32, testnet=True)
        client_b = BinanceClient(api_key="b" * 32, api_secret="b" * 32, testnet=True)
        resp = _fake_aiohttp_response(200, headers={}, json_body={"ok": True})
        _patch_session(client_b, resp)

        # client_b 发请求前应等待
        await client_b._request_once("GET", "/fapi/v1/time", None, False)
        assert len(captured_sleep.calls) == 1
        assert captured_sleep.calls[0] == pytest.approx(30.0, abs=0.01)

        await client_a.close()
        await client_b.close()

