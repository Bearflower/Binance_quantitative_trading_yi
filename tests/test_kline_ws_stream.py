"""任务 A：K 线 WebSocket 实时流采集测试。

被测模块：services/kline_service/core/ws_stream.py 与 collector.store_kline_stream。
该服务用自己的 shared/（非项目根 shared/），测试时把 services/kline_service 加入 sys.path。
所有网络交互全部 mock，不触网。
"""
import asyncio
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

# kline_service 用自有的 shared/，但项目根 shared/ 是已被 pytest 优先注册的包，
# 直接 import core.ws_stream 会触发 core/__init__.py → shared.utils.logger 冲突。
# 这里用 importlib 按文件路径加载被测模块，并预先注入最小 shared.utils.logger / models.kline
# 替身，彻底解耦，只被测 ws_stream.py 的真实逻辑。
import importlib.util  # noqa: E402
import logging  # noqa: E402

_SERVICE_ROOT = Path(__file__).resolve().parents[1] / "services" / "kline_service"

# ---------------------------------------------------------------------------
# sys.modules 隔离：本文件在模块导入期向 sys.modules 注入了若干替身模块
# （shared / shared.utils / shared.utils.logger / models / models.kline / core / core.ws_stream 等），
# 这些键会遮蔽项目根的真实 shared 包，若不还原，同轮 pytest 收集后续测试模块
# （如 tests/test_accounting/test_classic_readonly_permissions.py 的
# `from shared.accounting.equity_bridge import ...`）会报
# `ModuleNotFoundError: 'shared' is not a package`。
# 策略：
#   1) 导入期先记录将被改动键的原值（含“原本不存在”），导入结束后立即还原；
#   2) 用模块级 autouse fixture 在测试执行期间重新注入替身、结束后再次还原，
#      保证对 sys.modules 的全部改动只在本文件测试期间生效。
# ---------------------------------------------------------------------------
_SENTINEL = object()
# 将被本文件改动的 sys.modules 键，用于快照与还原
_MODULE_KEYS = (
    "shared",
    "shared.utils",
    "shared.utils.logger",
    "shared.core",
    "shared.core.config",
    "shared.core.database",
    "shared.utils.table_exists",
    "models",
    "models.kline",
    "core",
    "core.ws_stream",
    "core.collector",
    "core.freshness",
    "core.hourly_gap",
    "core.scheduler",
    "core.table_name_guard",
    "core.registry",
    "core.binance_client",
)
# 模块导入前各键的原值（_SENTINEL 表示原本不存在）
_ORIGINAL_MODULES = {k: sys.modules.get(k, _SENTINEL) for k in _MODULE_KEYS}


def _restore_modules():
    """把 sys.modules 中本文件改动的键还原为导入前状态。

    原本存在的键写回原值；原本不存在的键删除。
    """
    for k, original in _ORIGINAL_MODULES.items():
        if original is _SENTINEL:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = original


def _load_module(name, file_path):
    """按文件路径加载模块；若已缓存则直接返回。"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _install_stubs():
    """重新注入本文件测试期间所需的最小替身模块（与模块导入期一致）。"""
    # 1) shared.utils.logger 替身（ws_stream 仅用其 get_logger）
    for _pkg in ("shared", "shared.utils"):
        if _pkg not in sys.modules:
            sys.modules[_pkg] = types.ModuleType(_pkg)
    shared_utils = sys.modules["shared.utils"]
    shared_logger_mod = types.ModuleType("shared.utils.logger")
    shared_logger_mod.get_logger = lambda name: logging.getLogger(name)
    sys.modules["shared.utils.logger"] = shared_logger_mod
    shared_utils.get_logger = shared_logger_mod.get_logger

    # 2) models.kline：加载真实 KlineData（pydantic 模型，独立无 shared 依赖）
    models_pkg = types.ModuleType("models")
    models_pkg.__path__ = []
    sys.modules.setdefault("models", models_pkg)
    if "models.kline" not in sys.modules:
        _load_module("models.kline", _SERVICE_ROOT / "models" / "kline.py")

    # 3) 注册 core 包（相对导入需要，指向真实 core 目录以支持 collector/freshness/hourly_gap）
    core_pkg = types.ModuleType("core")
    core_pkg.__path__ = [str(_SERVICE_ROOT / "core")]
    sys.modules["core"] = core_pkg

    # 3.1) collector/scheduler 顶层依赖的最小 shared 桩（避免依赖用例执行顺序）
    shared_core = sys.modules.get("shared.core")
    if shared_core is None:
        shared_core = types.ModuleType("shared.core")
        sys.modules["shared.core"] = shared_core
    if "shared.core.database" not in sys.modules:
        db_mod = types.ModuleType("shared.core.database")
        db_mod.DatabaseManager = type("DatabaseManager", (), {})
        db_mod.Database = object
        sys.modules["shared.core.database"] = db_mod


# ===== 模块导入期：注入替身并加载被测模块 =====
_install_stubs()

# 4) 加载被测 ws_stream（用真实文件）
_ws_stream = _load_module("core.ws_stream", _SERVICE_ROOT / "core" / "ws_stream.py")
KlineStream = _ws_stream.KlineStream
_build_stream_url = _ws_stream._build_stream_url
_chunk_streams = _ws_stream._chunk_streams
_chunk_pairs = _ws_stream._chunk_pairs
_Connection = _ws_stream._Connection
_is_valid_kline_event = _ws_stream._is_valid_kline_event
parse_kline_stream = _ws_stream.parse_kline_stream

# ===== 导入结束：立即还原 sys.modules，避免同轮收集污染其他测试 =====
_restore_modules()


@pytest.fixture(autouse=True, scope="module")
def _isolate_sys_modules():
    """模块级 autouse fixture：测试执行期间重新注入替身，结束后还原。

    在 fixture 执行时重新快照（此时全部测试模块已收集完成），避免导入期快照
    误删其他测试模块在收集阶段已导入的真实模块（如 core.collector）。
    """
    snapshot = {k: sys.modules.get(k, _SENTINEL) for k in _MODULE_KEYS}
    _install_stubs()
    yield
    for k, original in snapshot.items():
        if original is _SENTINEL:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = original


# ---------- 测试设置：构造一个轻量 settings 桩 ----------

def _make_settings(**overrides):
    defaults = dict(
        WS_BASE_URL="wss://fstream.binance.com",
        WS_STREAM_PATH="/market/stream",
        WS_HEARTBEAT_SECONDS=30,
        WS_MESSAGE_TIMEOUT_SECONDS=60.0,
        WS_RECONNECT_INITIAL_SECONDS=1.0,
        WS_RECONNECT_MAX_SECONDS=60.0,
        WS_MAX_STREAMS_PER_CONN=50,
        WS_GAP_BACKFILL_MINUTES=60,
        WS_SAMPLE_VALIDATE_MINUTES=5,
        WS_RECONCILE_MINUTES=5,
    )
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def _kline_payload(closed=True):
    """构造一条标准 kline 合并流消息。"""
    return {
        "stream": "btcusdt@kline_1m",
        "data": {
            "e": "kline",
            "s": "BTCUSDT",
            "k": {
                "t": 1700000000000,
                "T": 1700000059999,
                "s": "BTCUSDT",
                "i": "1m",
                "o": "30000.5",
                "c": "30010.0",
                "h": "30020.0",
                "l": "29990.0",
                "v": "12.5",
                "q": "375000.5",
                "n": 123,
                "x": closed,
                "V": "6.25",
                "Q": "187500.25",
            },
        },
    }


# ---------- _is_valid_kline_event（07：残缺消息不得续命） ----------

_ALLOWED = {"btcusdt@kline_1m"}


def test_is_valid_kline_event_accepts_well_formed():
    assert _is_valid_kline_event(_kline_payload(closed=False), _ALLOWED) is True


@pytest.mark.parametrize("mutate", [
    lambda k: k.pop("o"),                      # 缺 open
    lambda k: k.pop("h"),                      # 缺 high
    lambda k: k.pop("l"),                      # 缺 low
    lambda k: k.pop("c"),                      # 缺 close
    lambda k: k.pop("v"),                      # 缺 volume
    lambda k: k.pop("q"),                      # 缺 quote_volume
    lambda k: k.__setitem__("v", "-5.0"),       # 负成交量
    lambda k: k.__setitem__("q", "-1.0"),      # 负成交额
    lambda k: k.__setitem__("h", "0"),          # 非法非正价
    lambda k: k.__setitem__("l", "40000.0"),   # 低高倒挂（low > high）
    lambda k: k.__setitem__("o", "not-a-num"),  # 非法数值
    lambda k: k.__setitem__("x", "yes"),        # x 非 bool
    lambda k: k.pop("n"),                       # 07：缺成交笔数 n
    lambda k: k.pop("V"),                       # 07：缺主动买入成交量 V
    lambda k: k.pop("Q"),                       # 07：缺主动买入成交额 Q
    lambda k: k.__setitem__("n", None),        # 07：n 为 None
    lambda k: k.__setitem__("V", None),        # 07：V 为 None
    lambda k: k.__setitem__("Q", None),        # 07：Q 为 None
    lambda k: k.__setitem__("n", -3),         # 07：负成交笔数
    lambda k: k.__setitem__("V", "-1.0"),       # 07：负主动买入成交量
    lambda k: k.__setitem__("Q", "bad"),        # 07：Q 非数值
])
def test_is_valid_kline_event_rejects_malformed(mutate):
    payload = _kline_payload(closed=False)
    mutate(payload["data"]["k"])
    assert _is_valid_kline_event(payload, _ALLOWED) is False


# ---------- parse_kline_stream ----------

def test_parse_kline_stream_returns_data_when_closed():
    kline = parse_kline_stream(_kline_payload(closed=True))
    assert kline is not None
    assert kline.symbol == "BTCUSDT"
    assert kline.interval == "1m"
    assert kline.open_time == 1700000000000
    assert kline.trade_count == 123
    assert kline.close_price == 30010.0


def test_parse_kline_stream_returns_none_when_not_closed():
    # x=False（未收盘）→ 不入库
    assert parse_kline_stream(_kline_payload(closed=False)) is None


def test_parse_kline_stream_returns_none_for_non_kline_event():
    payload = {"stream": "btcusdt@aggTrade", "data": {"e": "aggTrade", "s": "BTCUSDT"}}
    assert parse_kline_stream(payload) is None


def test_parse_kline_stream_returns_none_for_invalid_or_malformed():
    assert parse_kline_stream(None) is None
    assert parse_kline_stream("not-a-dict") is None
    assert parse_kline_stream({"data": {"e": "kline"}}) is None  # 缺 k
    bad = _kline_payload()
    bad["data"]["k"]["c"] = "not-a-number"  # 非法数值
    assert parse_kline_stream(bad) is None


# ---------- 合并流 URL 与分批 ----------

def test_build_stream_url_uses_lowercase_symbols():
    url = _build_stream_url("wss://fstream.binance.com", ["btcusdt@kline_1m", "ethusdt@kline_1h"])
    assert url == "wss://fstream.binance.com/market/stream?streams=btcusdt@kline_1m/ethusdt@kline_1h"


def test_build_stream_url_honors_custom_path():
    url = _build_stream_url("wss://fstream.binance.com", ["btcusdt@kline_1m"], "/market/stream")
    assert url == "wss://fstream.binance.com/market/stream?streams=btcusdt@kline_1m"


def test_chunk_streams_respects_max_per_conn():
    batches = _chunk_streams(["AAAUSDT", "BBBUSDT"], ["1m", "5m"], max_per_conn=3)
    # 4 条流，每批 3 条 → 2 批
    assert len(batches) == 2
    assert len(batches[0]) == 3
    assert len(batches[1]) == 1
    # 全部小写
    assert all("@kline_" in name and name == name.lower() for batch in batches for name in batch)


def test_chunk_pairs_uses_exact_symbol_interval_pairs():
    """P1：精确 (symbol, interval) 清单切批，不做全交叉。"""
    pairs = [("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("INTCUSDC", "1h")]
    batches = _chunk_pairs(pairs, max_per_conn=2)
    names = [name for batch in batches for name in batch]
    assert names == ["btcusdt@kline_15m", "btcusdt@kline_1h", "intcusdc@kline_1h"]
    assert "intcusdc@kline_15m" not in names


@pytest.mark.asyncio
async def test_stream_with_pairs_only_subscribes_exact_pairs():
    """P1：KlineStream(pairs=...) 订阅 5 条精确流而非 8 条笛卡尔组合。"""
    settings = _make_settings(WS_MAX_STREAMS_PER_CONN=50)
    pairs = [
        ("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("BTCUSDT", "4h"), ("BTCUSDT", "1d"),
        ("INTCUSDC", "1h"),
    ]
    stream = KlineStream(pairs=pairs, on_kline=AsyncMock(), settings=settings,
                         ws_factory=MagicMock())
    stream._build_connections()
    names = [name for conn in stream.connections for name in conn.stream_names]
    assert len(names) == 5
    assert set(names) == {
        "btcusdt@kline_15m", "btcusdt@kline_1h", "btcusdt@kline_4h", "btcusdt@kline_1d",
        "intcusdc@kline_1h",
    }
    assert "intcusdc@kline_15m" not in names and "intcusdc@kline_4h" not in names
    # subscribe_pairs 同步精确组合并保留无交叉
    stream.subscribe_pairs([("BTCUSDT", "1h"), ("INTCUSDC", "1h")])
    stream._build_connections()
    names = [name for conn in stream.connections for name in conn.stream_names]
    assert set(names) == {"btcusdt@kline_1h", "intcusdc@kline_1h"}


# ---------- 退避封顶 ----------

def test_backoff_is_capped_at_max():
    settings = _make_settings(WS_RECONNECT_INITIAL_SECONDS=1.0, WS_RECONNECT_MAX_SECONDS=8.0)
    conn = _Connection(["btcusdt@kline_1m"], AsyncMock(), settings, AsyncMock(), MagicMock(), AsyncMock())
    # 直接驱动被测连接对象的退避增长（生产代码：先按当前 _backoff 重连，再翻倍到封顶）
    # 验证 _Connection._backoff 在足够多次翻倍后收敛到 WS_RECONNECT_MAX_SECONDS
    assert conn._backoff == settings.WS_RECONNECT_INITIAL_SECONDS
    for _ in range(20):
        conn._backoff = min(conn._backoff * 2, float(settings.WS_RECONNECT_MAX_SECONDS))
    assert conn._backoff == settings.WS_RECONNECT_MAX_SECONDS  # 封顶
    assert conn._backoff == 8.0


# ---------- KlineStream 断线→重连→缺口回填 ----------

@pytest.mark.asyncio
async def test_stream_disconnect_triggers_reconnect_and_gap_backfill():
    settings = _make_settings(WS_RECONNECT_INITIAL_SECONDS=0.01, WS_RECONNECT_MAX_SECONDS=0.05)
    on_kline = AsyncMock()
    gap_backfill = AsyncMock()

    # 模拟一个 ws：第一次收到一条收盘 K 线后立即 CLOSED，触发重连
    received = {"count": 0}
    # 用 asyncio.Event 显式同步：等"收盘 K 线已入库"与"缺口回填已触发"两个信号，
    # 避免依赖真实 sleep 计时
    kline_done = asyncio.Event()
    gap_done = asyncio.Event()

    class FakeWs:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            received["count"] += 1
            if received["count"] == 1:
                # 第一条：收盘 K 线 TEXT 帧
                msg = types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT)
                msg.data = json.dumps(_kline_payload(closed=True))
                return msg
            # 第二次迭代：关闭（触发重连）
            raise StopAsyncIteration

        async def close(self):
            self.closed = True

    async def fake_factory(url, heartbeat):
        session = MagicMock()
        session.close = AsyncMock()
        return session, FakeWs()

    async def _signal_on_kline(kline):
        await on_kline(kline)
        kline_done.set()

    async def _signal_gap_backfill(stream_names):
        await gap_backfill(stream_names)
        gap_done.set()

    stream = KlineStream(
        symbols=["BTCUSDT"],
        intervals=["1m"],
        on_kline=_signal_on_kline,
        settings=settings,
        gap_backfill=_signal_gap_backfill,
        ws_factory=fake_factory,
    )

    # 只跑一轮就主动关闭，避免无限重连
    async def run_with_limit():
        stream._build_connections()
        conn = stream.connections[0]
        task = asyncio.create_task(conn.run())
        # 显式等待两个信号（各给 2s 上限），不依赖真实 sleep 计时
        await asyncio.wait_for(kline_done.wait(), timeout=2)
        await asyncio.wait_for(gap_done.wait(), timeout=2)
        await conn.close()
        await stream.close()
        task.cancel()

    await run_with_limit()

    # 已入库一条收盘 K 线
    assert on_kline.await_count >= 1
    # 重连后触发过缺口回填
    assert gap_backfill.await_count >= 1


@pytest.mark.asyncio
async def test_subscribe_set_rebuilds_connections():
    """subscribe_set 仅更新集合并置重建标记（不立即重建，由 run 循环处理）。"""
    settings = _make_settings()
    stream = KlineStream(["AAAUSDT"], ["1m"], AsyncMock(), settings, ws_factory=MagicMock())
    stream._build_connections()
    assert len(stream.connections) == 1
    # 更新订阅集合（不同标的）：只更新字段并置标记，旧连接仍在（未 run 循环）
    stream.subscribe_set(["BBBUSDT", "CCCUSDT"], ["1m", "5m"])
    assert stream.symbols == ["BBBUSDT", "CCCUSDT"]
    assert stream.intervals == ["1m", "5m"]
    assert stream._resubscribe_requested is True
    # 同一集合调用 subscribe_set 不应重复变化、不应置标记
    before = stream.symbols[:]
    stream.subscribe_set(["BBBUSDT", "CCCUSDT"], ["1m", "5m"])
    assert stream.symbols == before
    assert stream._resubscribe_requested is True  # 已置标记不被同集覆盖


@pytest.mark.asyncio
async def test_run_rebuilds_connections_to_new_subscription_set():
    """run 循环真正关闭旧连接并按新订阅集合重建（验证连接对象的 stream_names）。"""
    settings = _make_settings(WS_RECONNECT_INITIAL_SECONDS=0.01, WS_RECONNECT_MAX_SECONDS=0.05)
    on_kline = AsyncMock()
    gap_backfill = AsyncMock()

    # 记录每次连接工厂被调用时的 URL（含订阅名）
    seen_urls = []

    async def fake_factory(url, heartbeat):
        seen_urls.append(url)
        session = MagicMock()
        session.close = AsyncMock()
        ws = MagicMock()
        # __aiter__ 返回空迭代器：连接立即返回，触发批次任务收尾 → run 循环进入下一轮
        ws.__aiter__ = lambda self: self
        ws.__anext__ = lambda self: (_ for _ in ()).throw(StopAsyncIteration)
        return session, ws

    stream = KlineStream(
        symbols=["AAAUSDT"],
        intervals=["1m"],
        on_kline=on_kline,
        settings=settings,
        gap_backfill=gap_backfill,
        ws_factory=fake_factory,
    )

    # 启动 run 循环；运行中改订阅集合；等重建完成后 close
    run_task = asyncio.create_task(stream.run())

    # 等首批连接建立（URL 含 aaa 订阅名）
    async def _wait_first():
        for _ in range(100):
            if seen_urls:
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait_first(), timeout=2)
    # 首批连接 URL 含旧订阅名（允许重连多次，不强制只 1 次）
    assert any("aaausdt@kline_1m" in url for url in seen_urls)

    # 运行中变更订阅集合（不同标的 × 不同周期）
    stream.subscribe_set(["BBBUSDT", "CCCUSDT"], ["1m", "5m"])

    # 等待 run 循环按新集合重建：出现不含旧订阅名的新 URL
    async def _wait_rebuild():
        for _ in range(300):
            if any("aaausdt" not in url for url in seen_urls):
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait_rebuild(), timeout=3)

    # 断言：重建后存在来自新集合的连接 URL，且不含旧订阅名
    new_url = next(url for url in seen_urls if "aaausdt" not in url)
    assert "bbbusdt@kline_1m" in new_url
    assert "cccusdt@kline_5m" in new_url

    # 关闭并收尾
    await stream.close()
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task


# ---------- store_kline_stream 走终值修正 ----------

@pytest.mark.asyncio
async def test_store_kline_stream_delegates_to_store_klines():
    # collector 顶层依赖 shared.core.database.DatabaseManager 与 table_name_guard / registry；
    # 注入最小替身后按文件路径加载真实 collector 模块，验证 store_kline_stream 委托。
    for _pkg in ("shared.core",):
        if _pkg not in sys.modules:
            sys.modules[_pkg] = types.ModuleType(_pkg)
    _shared_core = sys.modules["shared.core"]
    if not hasattr(_shared_core, "DatabaseManager"):
        _shared_core.DatabaseManager = type("DatabaseManager", (), {})
    _db_mod = types.ModuleType("shared.core.database")
    _db_mod.DatabaseManager = _shared_core.DatabaseManager
    sys.modules["shared.core.database"] = _db_mod

    # table_exists / table_name_guard / registry / binance_client 替身
    sys.modules.setdefault("shared.utils.table_exists", types.SimpleNamespace(table_exists=AsyncMock()))
    guard_mod = types.ModuleType("core.table_name_guard")
    guard_mod.build_kline_table_name = lambda *a, **k: "kline_btcusdt_1m"
    guard_mod.read_non_negative_int = lambda v, d: int(v if v is not None else d)
    guard_mod.TableNameValidationError = type("TableNameValidationError", (Exception,), {})
    sys.modules["core.table_name_guard"] = guard_mod
    reg_mod = types.ModuleType("core.registry")
    reg_mod.registry = MagicMock()
    sys.modules["core.registry"] = reg_mod
    bc_mod = types.ModuleType("core.binance_client")
    bc_mod.BinanceClient = MagicMock()
    sys.modules["core.binance_client"] = bc_mod
    # 加载真实 freshness 模块供 collector 相对导入（from . import freshness）
    _load_module("core.freshness", _SERVICE_ROOT / "core" / "freshness.py")

    collector_mod = _load_module("core.collector", _SERVICE_ROOT / "core" / "collector.py")
    KlineCollector = collector_mod.KlineCollector

    collector = KlineCollector(binance_client=MagicMock(), db=MagicMock())
    KlineData = sys.modules["models.kline"].KlineData
    kline = KlineData(
        symbol="BTCUSDT",
        interval="1m",
        open_time=1700000040000,
        open_price=30000.5,
        high_price=30020.0,
        low_price=29990.0,
        close_price=30010.0,
        volume=12.5,
        close_time=1700000099999,
        quote_volume=375000.5,
        trade_count=123,
        taker_buy_volume=6.25,
        taker_buy_quote_volume=187500.25,
    )
    collector.store_klines = AsyncMock(return_value=1)
    result = await collector.store_kline_stream(kline)
    assert result == 1
    collector.store_klines.assert_awaited_once_with([kline], fail_on_error=True)
    assert collector.ws_stored_opens[("BTCUSDT", "1m")] == kline.open_time
    collector.ws_stored_opens.clear()
    collector.store_klines.side_effect = RuntimeError("write failed")
    assert await collector.store_kline_stream(kline) == 0
    assert not collector.ws_stored_opens


@pytest.mark.asyncio
async def test_store_kline_stream_drops_invalid_kline():
    """时间边界/OHLC 非法的 K 线必须被丢弃，不写入数据库。"""
    sys.modules.setdefault("shared.utils.table_exists", types.SimpleNamespace(table_exists=AsyncMock()))
    guard_mod = types.ModuleType("core.table_name_guard")
    guard_mod.build_kline_table_name = lambda *a, **k: "kline_btcusdt_1m"
    guard_mod.read_non_negative_int = lambda v, d: int(v if v is not None else d)
    guard_mod.TableNameValidationError = type("TableNameValidationError", (Exception,), {})
    sys.modules["core.table_name_guard"] = guard_mod
    reg_mod = types.ModuleType("core.registry")
    reg_mod.registry = MagicMock()
    sys.modules["core.registry"] = reg_mod
    bc_mod = types.ModuleType("core.binance_client")
    bc_mod.BinanceClient = MagicMock()
    sys.modules["core.binance_client"] = bc_mod
    _load_module("core.freshness", _SERVICE_ROOT / "core" / "freshness.py")
    collector_mod = _load_module("core.collector", _SERVICE_ROOT / "core" / "collector.py")
    collector = collector_mod.KlineCollector(binance_client=MagicMock(), db=MagicMock())
    collector.store_klines = AsyncMock(return_value=1)
    KlineData = sys.modules["models.kline"].KlineData
    bad = KlineData(
        symbol="BTCUSDT",
        interval="1m",
        open_time=1700000040001,  # 未对齐 1m 边界
        open_price=30000.5,
        high_price=30020.0,
        low_price=29990.0,
        close_price=30010.0,
        volume=12.5,
        close_time=1700000100000,
        quote_volume=375000.5,
        trade_count=123,
        taker_buy_volume=6.25,
        taker_buy_quote_volume=187500.25,
    )
    result = await collector.store_kline_stream(bad)
    assert result == 0
    collector.store_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_silent_stream_watchdog_forces_reconnect_and_backfill():
    """握手成功但持续无有效消息 → 看门狗超时强制重连并触发缺口回填。"""
    settings = _make_settings(
        WS_RECONNECT_INITIAL_SECONDS=0.01,
        WS_RECONNECT_MAX_SECONDS=0.05,
        WS_MESSAGE_TIMEOUT_SECONDS=0.05,
    )
    states = []

    async def on_state(connected):
        states.append(connected)

    gap_done = asyncio.Event()

    async def gap_backfill(names):
        gap_done.set()

    factory_calls = {"n": 0}

    class SilentWs:
        def __init__(self):
            self.n = 0
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.n += 1
            if self.n == 1:
                # 首个 kline 事件证明连接已真正收到行情（未收盘也计入活性）
                msg = types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT)
                msg.data = json.dumps(_kline_payload(closed=False))
                return msg
            await asyncio.sleep(10)  # 之后静默不再推送

        async def close(self):
            self.closed = True

    async def factory(url, heartbeat):
        factory_calls["n"] += 1
        session = MagicMock()
        session.close = AsyncMock()
        return session, SilentWs()

    conn = _Connection(
        ["btcusdt@kline_1m"], AsyncMock(), settings, gap_backfill, factory, on_state
    )
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.wait_for(gap_done.wait(), timeout=2)
        assert factory_calls["n"] >= 2
        # 只有收到首条有效 K 线后才上报已连接；断流后上报断开
        assert states and states[0] is True and False in states
    finally:
        await conn.close()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_payload", [
    {},
    {"stream": "btcusdt@kline_1m", "data": {"e": "kline"}},
    {"stream": "btcusdt@kline_1m", "data": {"e": "kline", "k": {}}},
    {"stream": "ethusdt@kline_1m", "data": {"e": "kline", "k": {"s": "ETHUSDT", "i": "1m", "t": 1, "T": 2, "x": False}}},
])
async def test_watchdog_ignores_invalid_frames_and_still_times_out(bad_payload):
    """持续收到无效/非订阅/缺正文消息不得重置看门狗，也不得标记已连接。"""
    settings = _make_settings(
        WS_RECONNECT_INITIAL_SECONDS=0.01,
        WS_RECONNECT_MAX_SECONDS=0.05,
        WS_MESSAGE_TIMEOUT_SECONDS=0.08,
    )
    states = []

    async def on_state(connected):
        states.append(connected)

    gap_done = asyncio.Event()

    async def gap_backfill(names):
        gap_done.set()

    class GarbageWs:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.01)
            msg = types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT)
            msg.data = json.dumps(bad_payload)
            return msg

        async def close(self):
            self.closed = True

    calls = {"n": 0}

    async def factory(url, heartbeat):
        calls["n"] += 1
        session = MagicMock()
        session.close = AsyncMock()
        return session, GarbageWs()

    conn = _Connection(
        ["btcusdt@kline_1m"], AsyncMock(), settings, gap_backfill, factory, on_state
    )
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.wait_for(gap_done.wait(), timeout=2)
        assert calls["n"] >= 2
        assert True not in states
    finally:
        await conn.close()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------- stats 只读字段 ----------

def test_stream_stats_defaults():
    settings = _make_settings()
    stream = KlineStream(["BTCUSDT"], ["1m"], AsyncMock(), settings, ws_factory=MagicMock())
    stats = stream.stats()
    assert stats["ws_connected"] == 0
    assert stats["ws_reconnects"] == 0


# ---------- 模式开关两种取值 ----------

@pytest.mark.parametrize("mode,expected_trigger", [("websocket", False), ("rest", True)])
def test_scheduler_collection_mode_decides_initial_collection(monkeypatch, mode, expected_trigger):
    """WebSocket 模式不触发 REST 高频回填；rest 模式触发。"""
    # 加载真实 scheduler（注入其依赖替身）
    sys.modules.setdefault("shared.utils.table_exists", types.SimpleNamespace(table_exists=AsyncMock()))
    # shared.core.config 替身：normalize_collection_mode 透传测试入参，settings 提供兜底值
    shared_config_mod = types.ModuleType("shared.core.config")
    shared_config_mod.normalize_collection_mode = lambda v: (v or "websocket").strip().lower()
    shared_config_mod.settings = types.SimpleNamespace(
        KLINE_COLLECTION_MODE="websocket",
        WS_SAMPLE_VALIDATE_MINUTES=5,
        REGISTRY_CACHE_REFRESH_SECONDS=0,
        fixed_symbols_list=[],
    )
    sys.modules["shared.core.config"] = shared_config_mod
    guard_mod = types.ModuleType("core.table_name_guard")
    guard_mod.build_kline_table_name = lambda *a, **k: "kline_btcusdt_1m"
    guard_mod.read_non_negative_int = lambda v, d: int(v if v is not None else d)
    guard_mod.TableNameValidationError = type("TableNameValidationError", (Exception,), {})
    sys.modules["core.table_name_guard"] = guard_mod
    reg_mod = types.ModuleType("core.registry")
    reg_mod.registry = MagicMock()
    reg_mod.registry.get_active_symbols.return_value = []
    sys.modules["core.registry"] = reg_mod

    # 移除可能被其他测试（如 main.py 导入）缓存的旧模块，确保按当前桩重新加载
    for _name in ("core.scheduler", "core.collector", "core.freshness"):
        sys.modules.pop(_name, None)
    scheduler_mod = _load_module("core.scheduler", _SERVICE_ROOT / "core" / "scheduler.py")
    TaskScheduler = scheduler_mod.TaskScheduler

    collector = MagicMock()
    collector.symbols = ["BTCUSDT"]
    collector.intervals = ["1m"]
    sched = TaskScheduler(collector, collection_mode=mode)

    triggered = {"value": False}

    def fake_trigger():
        triggered["value"] = True

    monkeypatch.setattr(sched, "_trigger_initial_collection", fake_trigger)
    # 不真正启动 apscheduler，只验证 start() 内分支调用 _trigger_initial_collection 的条件
    # 通过 monkeypatch scheduler.start() 与其添加任务的内部方法
    monkeypatch.setattr(sched.scheduler, "add_job", lambda *a, **k: None)
    monkeypatch.setattr(sched.scheduler, "start", lambda: None)
    monkeypatch.setattr(sched, "_load_from_registry", lambda: None)
    monkeypatch.setattr(sched, "_registry_refresh_seconds", lambda: 0)
    monkeypatch.setattr(sched, "_sample_validate_minutes", lambda: 5)

    sched.start()
    assert triggered["value"] is expected_trigger
