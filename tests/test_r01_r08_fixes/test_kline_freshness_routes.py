"""K 线新鲜度读路径与健康检查测试（使用假连接，不触达真实 DB）。"""
import json
import time
from datetime import datetime

import pytest

from api import routes
from test_kline_table_name_guard_r01 import _FakeConn, _FakeDB

_CORE_SYMBOLS = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT")
_CORE_INTERVALS = ("15m", "1h", "4h")
_STEP_MS = {"15m": 900000, "1h": 3600000, "4h": 14400000}


def _row_for(interval: str, open_ms: int) -> dict:
    step = _STEP_MS[interval]
    return {
        "open_time": datetime.utcfromtimestamp(open_ms / 1000),
        "close_time": datetime.utcfromtimestamp((open_ms + step - 1) / 1000),
        "open_price": "100.0",
        "high_price": "110.0",
        "low_price": "90.0",
        "close_price": "105.0",
        "volume": "12.0",
        "quote_volume": "1000.0",
        "trade_count": 5,
        "taker_buy_volume": "6.0",
        "taker_buy_quote_volume": "500.0",
    }


class _FreshnessConn(_FakeConn):
    """按查询表名返回对应周期的行情行；可指定某个 (symbol, interval) 为过期。"""

    def __init__(self, now_ms: int, stale_for=None, multiplier: int = 1):
        super().__init__(table_exists=True, rows=[])
        self.now_ms = now_ms
        self.stale_for = stale_for
        self.multiplier = multiplier

    def _rows_for(self, query: str):
        for symbol in _CORE_SYMBOLS:
            for interval in _CORE_INTERVALS:
                target = f"kline_{symbol.lower()}_{interval}"
                if target in query:
                    step = _STEP_MS[interval]
                    latest = int(self.now_ms) // step * step - step
                    if self.stale_for == (symbol, interval):
                        latest -= 100 * step
                    rows = []
                    count = self.multiplier if self.multiplier > 1 else 1
                    for i in range(count):
                        rows.append(_row_for(interval, latest - i * step))
                    return rows
        return []

    async def fetch_all(self, query, params=None):
        self.fetch_all_calls.append((query, params))
        return self._rows_for(query)


@pytest.fixture(autouse=True)
def _reset_routes_globals():
    old_db, old_collector = routes.db, routes.collector
    routes.db, routes.collector = None, None
    routes._table_exists_cache.clear()
    yield
    routes.db, routes.collector = old_db, old_collector
    routes._table_exists_cache.clear()


@pytest.mark.asyncio
async def test_latest_returns_fresh_metadata_when_current():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms))
    result = await routes.get_latest_klines(symbol="BTCUSDT", interval="15m", limit=10)
    assert result["code"] == 0
    assert result["fresh"] is True
    assert result["freshness"]["reason"] == "fresh"
    assert result["freshness"]["lag_bars"] == 0


@pytest.mark.asyncio
async def test_latest_stale_returns_503_and_can_opt_in_allow_stale():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms, stale_for=("BTCUSDT", "15m")))
    response = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["code"] == 503 and "过期" in body["message"]
    assert body["freshness"]["fresh"] is False
    assert body["freshness"]["lag_bars"] == 100

    allowed = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=True
    )
    assert allowed["code"] == 0 and allowed["fresh"] is False


@pytest.mark.asyncio
async def test_latest_historical_query_is_not_stale_blocked():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms, stale_for=("BTCUSDT", "15m")))
    result = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, closed_before_ms=now_ms - 10_000_000
    )
    assert result["code"] == 0
    assert "fresh" not in result


@pytest.mark.asyncio
async def test_indicators_stale_returns_503():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms, stale_for=("BTCUSDT", "1h"), multiplier=20))
    response = await routes.get_indicators(
        symbol="BTCUSDT", interval="1h", period=10, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["lag_bars"] == 100


class _GapConn(_FreshnessConn):
    """返回最近若干根窗口中故意缺失一根的行情行。"""

    def __init__(self, now_ms: int, interval: str = "15m", count: int = 10, missing_index: int = 5):
        super().__init__(now_ms)
        self.interval = interval
        self.count = count
        self.missing_index = missing_index

    def _rows_for(self, query: str):
        step = _STEP_MS[self.interval]
        expected = int(self.now_ms) // step * step - step
        return [
            _row_for(self.interval, expected - i * step)
            for i in range(self.count)
            if i != self.missing_index
        ]


@pytest.mark.asyncio
async def test_latest_window_gap_returns_503_and_is_not_fresh():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_GapConn(now_ms))
    response = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert "不连续" in body["message"]
    assert body["freshness"]["fresh"] is False
    assert body["freshness"]["reason"] == "window_gap"
    assert body["freshness"]["contiguous"] is False
    assert body["freshness"]["missing_bars"] == 1

    allowed = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=True
    )
    assert allowed["code"] == 0
    assert allowed["fresh"] is False
    assert allowed["contiguous"] is False
    assert allowed["missing_bars"] == 1


@pytest.mark.asyncio
async def test_indicators_window_gap_returns_503():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_GapConn(now_ms, interval="1h", count=25))
    response = await routes.get_indicators(
        symbol="BTCUSDT", interval="1h", period=20, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["reason"] == "window_gap"
    assert body["freshness"]["missing_bars"] == 1


@pytest.mark.asyncio
async def test_health_healthy_only_when_all_core_tables_fresh():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms))
    result = await routes.health_check()
    assert result["status"] == "healthy"
    assert result["freshness"]["checked"] == 15


@pytest.mark.asyncio
async def test_health_returns_503_when_any_core_table_stale():
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_FreshnessConn(now_ms, stale_for=("ETHUSDT", "1h")))
    response = await routes.health_check()
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["status"] == "unhealthy" and body["reason"] == "kline_stale"
    stale = body["stale"]
    assert any(item["symbol"] == "ETHUSDT" and item["interval"] == "1h" for item in stale)
    assert all(item["fresh"] is False for item in stale)


@pytest.mark.asyncio
async def test_health_returns_503_without_database():
    routes.db = None
    response = await routes.health_check()
    assert response.status_code == 503
    assert json.loads(response.body)["reason"] == "database_not_initialized"


# ---------- 06 修复：窗口内部异常行（非最新行）不得被返回/参与指标计算 ----------

class _InternalBadRowConn(_FreshnessConn):
    """返回的行情窗口中，最新行合法、中间行故意非法（负成交量）。"""

    def _rows_for(self, query: str):
        step = _STEP_MS["15m"]
        expected = int(self.now_ms) // step * step - step
        rows = [_row_for("15m", expected - i * step) for i in range(3)]
        rows[1]["volume"] = "-1.0"  # 中间行（非最新）负成交量
        return rows


@pytest.mark.asyncio
async def test_latest_rejects_internal_invalid_row_in_window():
    """窗口中间行非法 → fresh=False，默认 503 拒绝返回。"""
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_InternalBadRowConn(now_ms))
    response = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["fresh"] is False
    assert "invalid_row" in body["freshness"]["reason"]


@pytest.mark.asyncio
async def test_indicators_rejects_internal_invalid_row_in_window():
    """指标计算前发现窗口内部异常行 → 503，不返回指标。"""
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_InternalBadRowConn(now_ms))
    response = await routes.get_indicators(
        symbol="BTCUSDT", interval="15m", period=3, allow_stale=False
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["fresh"] is False
    assert "invalid_row" in body["freshness"]["reason"]


@pytest.mark.asyncio
async def test_latest_rejects_internal_invalid_row_even_with_allow_stale():
    """内部异常行属数据合法性问题：allow_stale=True 也必须 503，不得放行返回。"""
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_InternalBadRowConn(now_ms))
    response = await routes.get_latest_klines(
        symbol="BTCUSDT", interval="15m", limit=10, allow_stale=True
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["fresh"] is False
    assert "invalid_row" in body["freshness"]["reason"]


@pytest.mark.asyncio
async def test_indicators_rejects_internal_invalid_row_even_with_allow_stale():
    """指标计算：内部异常行 + allow_stale=True 仍 503，不得用异常行计算指标。"""
    now_ms = int(time.time() * 1000)
    routes.db = _FakeDB(_InternalBadRowConn(now_ms))
    response = await routes.get_indicators(
        symbol="BTCUSDT", interval="15m", period=3, allow_stale=True
    )
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["freshness"]["fresh"] is False
    assert "invalid_row" in body["freshness"]["reason"]
