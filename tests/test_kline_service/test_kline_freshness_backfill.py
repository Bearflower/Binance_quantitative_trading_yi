"""K 线行情新鲜度、完整性校验与缺口自动回补测试。

全部使用替身：不连接数据库/交易所。
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.kline_service.models.kline import KlineData


def _db_dt(ms):
    """生成 DB 侧 naive UTC datetime（与 kline 表写入口径一致）。"""
    return datetime(1970, 1, 1) + timedelta(milliseconds=ms)


def _make_kline(open_ms, interval="15m", symbol="BTCUSDT"):
    step = {"15m": 900000, "1h": 3600000, "4h": 14400000, "1m": 60000}[interval]
    return KlineData(
        symbol=symbol,
        interval=interval,
        open_time=open_ms,
        open_price=100.0,
        high_price=101.0,
        low_price=99.0,
        close_price=100.5,
        volume=10.0,
        close_time=open_ms + step - 1,
        quote_volume=1000.0,
        trade_count=5,
        taker_buy_volume=4.0,
        taker_buy_quote_volume=400.0,
    )


def _make_row(open_ms, interval="15m"):
    step = {"15m": 900000, "1h": 3600000, "4h": 14400000, "1m": 60000}[interval]
    return {
        "open_time": _db_dt(open_ms),
        "close_time": _db_dt(open_ms + step - 1),
        "open_price": 100.0,
        "high_price": 101.0,
        "low_price": 99.0,
        "close_price": 100.5,
        "volume": 10.0,
        "quote_volume": 1000.0,
        "trade_count": 5,
        "taker_buy_volume": 4.0,
        "taker_buy_quote_volume": 400.0,
    }


@pytest.fixture
def collector():
    from services.kline_service.core.collector import KlineCollector

    return KlineCollector(binance_client=MagicMock(), db=MagicMock())


# ---------- freshness.assess ----------

def test_assess_fresh_stale_and_boundaries():
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000  # 非对齐时刻也应向前取整到上一根已收盘 K 线
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    assert expected % step == 0

    fresh = freshness.assess("15m", expected, now_ms)
    assert fresh["fresh"] is True and fresh["reason"] == "fresh"
    assert fresh["lag_bars"] == 0

    stale = freshness.assess("15m", expected - 100 * step, now_ms)
    assert stale["fresh"] is False and stale["reason"] == "stale"
    assert stale["lag_bars"] == 100

    misaligned = freshness.assess("15m", expected + 1, now_ms)
    assert misaligned["fresh"] is False and misaligned["reason"] == "misaligned_open_time"

    future = freshness.assess("15m", expected + step, now_ms)
    assert future["fresh"] is False and future["reason"] == "future_kline"

    missing = freshness.assess("15m", None, now_ms)
    assert missing["fresh"] is False and missing["reason"] == "no_kline"

    unknown = freshness.assess("3x", expected, now_ms)
    assert unknown["fresh"] is False and unknown["reason"] == "unknown_interval"


def test_assess_allows_configured_lag():
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    lag1 = freshness.assess("15m", expected - step, now_ms, max_lag_bars=1)
    assert lag1["fresh"] is True and lag1["lag_bars"] == 1
    assert freshness.assess("15m", expected - 2 * step, now_ms, max_lag_bars=1)["fresh"] is False


def test_validate_values_rejects_bad_ohlc_and_boundaries():
    from services.kline_service.core import freshness

    step = 900000
    open_ms = 1_700_000_000_000 - (1_700_000_000_000 % step)
    good = _make_kline(open_ms)
    assert freshness.validate_kline(good) is None
    assert freshness.validate_row(_make_row(open_ms), "15m") is None

    bad_close_time = _make_kline(open_ms)
    bad_close_time.close_time = open_ms + step  # 差 1ms 边界
    assert freshness.validate_kline(bad_close_time) == "close_time_not_matching_interval"

    bad_align = _make_kline(open_ms + 1)
    assert freshness.validate_kline(bad_align) == "open_time_not_aligned"

    bad_ohlc = _make_kline(open_ms)
    bad_ohlc.high_price = 99.5  # high < close
    assert freshness.validate_kline(bad_ohlc) == "ohlc_inconsistent"

    neg_vol = _make_kline(open_ms)
    neg_vol.volume = -1.0
    assert freshness.validate_kline(neg_vol) == "negative_volume"

    assert freshness.utc_ms_from_db(_db_dt(open_ms)) == open_ms


# ---------- backfill_gap ----------

@pytest.mark.asyncio
async def test_backfill_gap_fetches_all_missing_bars_from_last_trusted(collector):
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    last_open = expected - 3 * step  # 缺 3 根
    window_start = expected - (168 * 3600_000 // step) * step
    expected_count = (expected - window_start) // step + 1
    missing = [last_open + step, last_open + 2 * step, expected]
    collector.latest_kline_row = AsyncMock(return_value=_make_row(last_open))
    collector._missing_open_ms = AsyncMock(side_effect=[missing, []])
    page = [_make_kline(m) for m in missing]
    collector.collect_klines = AsyncMock(return_value=page)
    collector.store_klines = AsyncMock(return_value=3)
    collector._verify_window_rows = AsyncMock(return_value=expected_count)

    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)

    assert result["gap_bars"] == 3
    assert result["missing_runs"] == 1
    assert result["pages"] == 1
    assert result["inserted"] == 3
    assert result["verified"] is True
    assert result["gap_start"] == window_start
    assert collector._missing_open_ms.await_args_list[0].args == (
        "BTCUSDT", "15m", window_start, expected, step
    )
    assert collector._missing_open_ms.await_args_list[1].args == (
        "BTCUSDT", "15m", window_start, expected, step
    )
    kwargs = collector.collect_klines.await_args.kwargs
    assert kwargs["start_time"] == last_open + step
    assert kwargs["end_time"] == expected + step - 1
    assert kwargs["strict_errors"] is True
    collector.store_klines.assert_awaited_once_with(page, fail_on_error=True)
    collector._verify_window_rows.assert_awaited_once_with(
        "BTCUSDT", "15m", window_start, expected
    )


@pytest.mark.asyncio
async def test_backfill_gap_is_noop_when_already_fresh(collector):
    from services.kline_service.core import freshness

    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    collector._missing_open_ms = AsyncMock(return_value=[])
    # 06：行数校验已归入 _verify_window_rows 单一来源，此处替身返回通过即可
    collector._verify_window_rows = AsyncMock(return_value=673)
    collector.collect_klines = AsyncMock()
    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    assert result["gap_bars"] == 0 and result["verified"] is True
    collector.collect_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_backfill_gap_rejects_missing_bar_continuity(collector):
    from services.kline_service.core import freshness

    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    last_open = expected - 3 * 900000  # 应补 3 根
    collector.latest_kline_row = AsyncMock(return_value=_make_row(last_open))
    collector._missing_open_ms = AsyncMock(
        side_effect=[[last_open + 900000, last_open + 1800000, expected]]
    )
    # 返回首尾但有缺口：缺 last+2*step，连续性校验必须拒绝
    collector.collect_klines = AsyncMock(
        return_value=[_make_kline(last_open + 900000), _make_kline(expected)]
    )
    collector.store_klines = AsyncMock(return_value=2)
    with pytest.raises(RuntimeError, match="不连续"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    collector.store_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_backfill_gap_paginates_across_multiple_pages(collector, monkeypatch):
    from services.kline_service.core import freshness
    from services.kline_service.core import collector as collector_mod

    monkeypatch.setattr(collector_mod, "_BACKFILL_PAGE_LIMIT", 2)
    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    last_open = expected - 5 * step  # 缺 5 根，每页 2 根 → 3 页
    window_start = expected - (168 * 3600_000 // step) * step
    expected_count = (expected - window_start) // step + 1
    collector.latest_kline_row = AsyncMock(return_value=_make_row(last_open))
    missing = [last_open + (i + 1) * step for i in range(5)]
    collector._missing_open_ms = AsyncMock(side_effect=[missing, []])

    remaining = [_make_kline(m) for m in missing]

    async def fake_collect(symbol, interval, start_time=None, end_time=None, limit=500, **kw):
        chunk = [k for k in remaining if k.open_time >= start_time][:limit]
        return chunk

    collector.collect_klines = fake_collect
    collector.store_klines = AsyncMock(return_value=2)
    collector._verify_window_rows = AsyncMock(return_value=expected_count)

    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    assert result["pages"] == 3
    assert result["gap_bars"] == 5
    assert result["missing_runs"] == 1


@pytest.mark.asyncio
async def test_backfill_gap_scans_and_fills_multiple_internal_runs(collector):
    """内部历史缺口（非末尾）必须按缺失区间分段补齐，而不是只看最新一根之后。"""
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    window_start = expected - (168 * 3600_000 // step) * step
    expected_count = (expected - window_start) // step + 1
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    run1 = [expected - 100 * step]
    run2 = [expected - 50 * step, expected - 49 * step]
    collector._missing_open_ms = AsyncMock(side_effect=[run1 + run2, []])

    seen_ranges = []

    async def fake_collect(symbol, interval, start_time=None, end_time=None, limit=500, **kw):
        seen_ranges.append((start_time, end_time))
        candidates = [_make_kline(m) for m in run1 + run2]
        return [k for k in candidates if k.open_time >= start_time and k.open_time <= end_time]

    collector.collect_klines = fake_collect
    collector.store_klines = AsyncMock(side_effect=[1, 2])
    collector._verify_window_rows = AsyncMock(return_value=expected_count)

    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    assert result["gap_bars"] == 3
    assert result["missing_runs"] == 2
    assert result["pages"] == 2
    assert result["inserted"] == 3
    assert seen_ranges[0] == (run1[0], run1[0] + step - 1)
    assert seen_ranges[1] == (run2[0], run2[-1] + step - 1)


@pytest.mark.asyncio
async def test_backfill_gap_fails_when_verification_still_finds_missing(collector):
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    missing = [expected - step]
    collector._missing_open_ms = AsyncMock(side_effect=[missing, missing])
    collector.collect_klines = AsyncMock(return_value=[_make_kline(expected - step)])
    collector.store_klines = AsyncMock(return_value=1)
    with pytest.raises(RuntimeError, match="仍有缺失"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)


@pytest.mark.asyncio
async def test_backfill_gap_fails_when_window_has_invalid_rows(collector):
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    window_start = expected - (168 * 3600_000 // step) * step
    expected_count = (expected - window_start) // step + 1
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    missing = [expected - step]
    collector._missing_open_ms = AsyncMock(side_effect=[missing, []])
    collector.collect_klines = AsyncMock(return_value=[_make_kline(expected - step)])
    collector.store_klines = AsyncMock(return_value=1)
    collector._verify_window_rows = AsyncMock(
        side_effect=RuntimeError("扫描窗口存在无效 K 线行（negative_volume）")
    )
    with pytest.raises(RuntimeError, match="无效 K 线行"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)


@pytest.mark.asyncio
async def test_backfill_gap_refuses_untrusted_last_row(collector):
    now_ms = 1_700_000_100_000
    bad_row = _make_row(1_700_000_000_000)
    bad_row["open_time"] = _db_dt(1_700_000_000_001)  # 未对齐
    collector.latest_kline_row = AsyncMock(return_value=bad_row)
    collector.collect_klines = AsyncMock()
    with pytest.raises(RuntimeError, match="最后一根 K 线不可信"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    collector.collect_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_backfill_gap_skips_missing_or_empty_table_by_default(collector):
    now_ms = 1_700_000_100_000
    collector.latest_kline_row = AsyncMock(return_value=None)
    collector.collect_klines = AsyncMock()
    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    assert result["gap_bars"] == 0
    assert result.get("skipped") == "empty_or_missing_table"
    collector.collect_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_gap_rows_validates_continuity_and_count(collector):
    step = 900000
    start = 1_700_000_100_000 - (1_700_000_100_000 % step)

    class _Conn:
        def __init__(self, rows):
            self.rows = rows

        async def fetch_all(self, query, params=None):
            return self.rows

    class _Ctx:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, *args):
            return False

    collector.db = MagicMock()
    collector.db.get_connection.return_value = _Ctx(_Conn([_make_row(start), _make_row(start + step)]))
    count = await collector._verify_gap_rows("BTCUSDT", "15m", start, start + step, step)
    assert count == 2

    collector.db.get_connection.return_value = _Ctx(_Conn([_make_row(start)]))
    with pytest.raises(RuntimeError, match="连续性核验失败"):
        await collector._verify_gap_rows("BTCUSDT", "15m", start, start + step, step)


@pytest.mark.asyncio
async def test_reconcile_all_continues_after_single_failure(collector):
    collector.backfill_gap = AsyncMock(side_effect=[
        {"gap_bars": 0, "inserted": 0},
        RuntimeError("boom"),
        {"gap_bars": 2, "inserted": 2},
    ])
    summary = await collector.reconcile_all([("BTCUSDT", "15m"), ("ETHUSDT", "15m"), ("BNBUSDT", "1h")])
    assert summary["checked"] == 3
    assert summary["failed"] == 1
    assert summary["backfilled"] == 1
    assert summary["filled_bars"] == 2
    assert "ETHUSDT 15m" in summary["failures"][0]


# ---------- 06 修复：无时间缺口但窗口内存在异常行必须显式失败 ----------

@pytest.mark.asyncio
async def test_backfill_gap_no_missing_but_invalid_row_fails(collector):
    """无时间缺口时，窗口内存在内部异常行（负成交量）必须逐行核验并显式失败。"""
    from services.kline_service.core import freshness

    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    step = 900000
    window_start = expected - (168 * 3600_000 // step) * step
    expected_count = (expected - window_start) // step + 1
    rows = [_make_row(window_start + i * step) for i in range(expected_count)]
    bad = _make_row(expected - 900000)
    bad["volume"] = -1.0  # 内部异常行：负成交量
    rows[-2] = bad
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    collector._missing_open_ms = AsyncMock(return_value=[])

    class _Conn:
        async def fetch_all(self, query, params=None):
            return rows

    class _Ctx:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *args):
            return False

    collector.db = MagicMock()
    collector.db.get_connection.return_value = _Ctx()
    with pytest.raises(RuntimeError, match="无效 K 线行"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)


@pytest.mark.asyncio
async def test_backfill_gap_no_missing_all_valid_passes(collector):
    """无时间缺口且全部行合法、行数完整时，逐行核验通过、verified=True 正常返回。"""
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    window_start = expected - (168 * 3600_000 // step) * step
    # 06：_verify_window_rows 现在做完整行数校验，必须返回期望网格行数
    expected_count = (expected - window_start) // step + 1
    full_rows = [_make_row(window_start + i * step) for i in range(expected_count)]
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    collector._missing_open_ms = AsyncMock(return_value=[])

    class _Conn:
        async def fetch_all(self, query, params=None):
            return full_rows

    class _Ctx:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *args):
            return False

    collector.db = MagicMock()
    collector.db.get_connection.return_value = _Ctx()
    result = await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)
    assert result["verified"] is True
    assert result["gap_bars"] == 0


@pytest.mark.asyncio
async def test_backfill_gap_no_missing_but_verify_window_empty_raises(collector):
    """06 反例：第一次缺口扫描返回空，但 _verify_window_rows 完整读取却为空，
    必须抛 RuntimeError（扫描窗口行数不符），不能返回 verified=True。"""
    from services.kline_service.core import freshness

    step = 900000
    now_ms = 1_700_000_100_000
    expected = freshness.expected_latest_open_ms("15m", now_ms)
    window_start = expected - (168 * 3600_000 // step) * step
    collector.latest_kline_row = AsyncMock(return_value=_make_row(expected))
    # 第一次缺口扫描：声称无缺口
    collector._missing_open_ms = AsyncMock(return_value=[])

    class _Conn:
        async def fetch_all(self, query, params=None):
            return []  # 第二次完整读取：空结果

    class _Ctx:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *args):
            return False

    collector.db = MagicMock()
    collector.db.get_connection.return_value = _Ctx()
    with pytest.raises(RuntimeError, match="扫描窗口行数不符"):
        await collector.backfill_gap("BTCUSDT", "15m", now_ms=now_ms)


@pytest.mark.asyncio
async def test_verify_window_rows_raises_when_interval_unknown(collector):
    """06：未知周期时 interval_ms 返回 None，必须抛 ValueError。"""
    collector.db = MagicMock()
    with pytest.raises(ValueError, match="不支持的新鲜度/回补周期"):
        await collector._verify_window_rows("BTCUSDT", "3x", 1_700_000_000_000, 1_700_000_100_000)



# ---------- 09 修复：XAUUSDT 纳入固定白名单，registry 过期不影响 ----------

def _load_real_config():
    """按文件路径加载真实 config（conftest 已把 shared.core.config mock 化）。"""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "services" / "kline_service" / "shared" / "core" / "config.py"
    spec = importlib.util.spec_from_file_location("real_kline_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Settings()


def test_xauusdt_in_fixed_symbols():
    """XAUUSDT 必须在静态白名单，避免 registry TTL 到期被清理后对账停更。"""
    settings = _load_real_config()
    assert "XAUUSDT" in [s.upper() for s in settings.fixed_symbols_list]


def test_xauusdt_whitelist_passes_write_path():
    """XAUUSDT 写路径 build_kline_table_name 白名单校验放行（不抛 TableNameValidationError）。"""
    from core.table_name_guard import build_kline_table_name

    settings = _load_real_config()
    table = build_kline_table_name("XAUUSDT", "1h", registry=None, settings=settings)
    assert table == "kline_xauusdt_1h"


def test_xauusdt_table_name_format_valid():
    """XAUUSDT 表名整体匹配 TABLE_NAME_PATTERN（格式合法，schema 走 search_path）。"""
    from core.table_name_guard import is_valid_table_name

    settings = _load_real_config()
    for interval in ("15m", "1h", "4h", "1d"):
        assert is_valid_table_name(f"kline_xauusdt_{interval}", settings=settings)
