"""12b(a)：mtpcs_entry_probe 窗口拆分与共享出站预算有界重试的单元测试。

只针对提取出的可测试小函数（_with_budget_retry / _scan_symbol_range），
不构造完整真实 db，验证：
- 6 天窗口降低请求次数（SCAN_WINDOW_DAYS 常量语义）；
- >=1000 截断时递归二分窗口继续扫描、不丢单；
- Deferred 一次后可重试成功；
- 截止时间已过则重新抛出 Deferred；
- 窗口缩到 1ms 仍 >=1000 才抛 RuntimeError。
"""
from datetime import datetime, timedelta, timezone
import time

import pytest

from ai_tuner.ops import mtpcs_entry_probe as probe
from shared import egress_budget

UTC = timezone.utc


def _make_order(cid="mt1t" + "a" * 32, order_id="1001", time_ms=1_800_000_000_000):
    """构造一个可被识别为 btc_eth 趋势首单的订单（cid 匹配 mt1t<hex>）。"""
    return {
        "clientOrderId": cid,
        "orderId": int(order_id),
        "reduceOnly": False,
        "executedQty": "0.001",
        "time": time_ms,
        "side": "BUY",
    }


def _make_trade(order_id="1001", symbol="BTCUSDT"):
    return {"orderId": int(order_id), "symbol": symbol, "time": 1_800_000_000_000,
            "qty": "0.001", "id": 999}


@pytest.mark.asyncio
async def test_with_budget_retry_succeeds_after_one_deferred(monkeypatch):
    """Deferred 抛一次后，第二次成功：有界重试不应吞掉成功结果。"""
    monkeypatch.setattr(probe, "_BUDGET_RETRY_SLEEP_SECONDS", 0.0)
    calls = []

    async def factory():
        calls.append(1)
        if len(calls) == 1:
            raise egress_budget.Deferred("本地出站预算让路")
        return "ok"

    result = await probe._with_budget_retry(factory, time.monotonic() + 10)
    assert result == "ok"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_with_budget_retry_raises_when_deadline_passed(monkeypatch):
    """截止时间已过：捕获 Deferred 后立即重新抛出，不再死等。"""
    monkeypatch.setattr(probe, "_BUDGET_RETRY_SLEEP_SECONDS", 0.0)

    async def factory():
        raise egress_budget.Deferred("持续让路")

    with pytest.raises(egress_budget.Deferred):
        await probe._with_budget_retry(factory, time.monotonic() - 1)


@pytest.mark.asyncio
async def test_with_budget_retry_does_not_swallow_other_exceptions():
    """非 Deferred 异常必须原样向上抛，不得被吞。"""
    async def factory():
        raise ValueError("真实故障")

    with pytest.raises(ValueError, match="真实故障"):
        await probe._with_budget_retry(factory, time.monotonic() + 10)


@pytest.mark.asyncio
async def test_scan_symbol_range_collects_valid_order():
    """正常窗口：订单被识别并落入 found。"""
    class FakeApi:
        async def get_order_history(self, symbol, start_ms, end_ms, limit=1000):
            return [_make_order()]

        async def get_user_trades(self, symbol, order_id=None, limit=1000):
            return [_make_trade()]

    found = []
    start = datetime(2026, 11, 24, tzinfo=UTC)
    end = start + timedelta(days=6)
    await probe._scan_symbol_range(
        FakeApi(), "BTCUSDT", start, end,
        found=found, reservations={}, recorded_owners={},
        deadline=time.monotonic() + 10,
    )
    assert len(found) == 1
    assert found[0][0] == "btc_eth"  # 策略识别正确
    assert found[0][4] == "trend"    # intent 识别正确


@pytest.mark.asyncio
async def test_scan_symbol_range_splits_when_truncated(monkeypatch):
    """>=1000 截断时递归二分窗口继续扫描，窄窗口扫到实际订单、不丢单。"""
    monkeypatch.setattr(probe, "_BUDGET_RETRY_SLEEP_SECONDS", 0.0)
    wide = timedelta(days=6)

    class SplittingApi:
        def __init__(self):
            self.history_spans = []

        async def get_order_history(self, symbol, start_ms, end_ms, limit=1000):
            span = end_ms - start_ms
            self.history_spans.append(span)
            if span > 86_400_000:  # 宽窗口：模拟被截断（>=1000）
                return [_make_order(order_id=str(i)) for i in range(1000)]
            # 窄窗口：返回真实可识别订单
            return [_make_order()]

        async def get_user_trades(self, symbol, order_id=None, limit=1000):
            return [_make_trade()]

    api = SplittingApi()
    found = []
    start = datetime(2026, 11, 24, tzinfo=UTC)
    await probe._scan_symbol_range(
        api, "BTCUSDT", start, start + wide,
        found=found, reservations={}, recorded_owners={},
        deadline=time.monotonic() + 30,
    )
    # 宽窗口被触发过截断，且二分后窄窗口扫到了真实订单
    assert any(span > 86_400_000 for span in api.history_spans)
    assert any(span <= 86_400_000 for span in api.history_spans)
    assert len(found) >= 1  # 窄窗口扫到的实际订单没有丢


@pytest.mark.asyncio
async def test_scan_symbol_range_raises_when_window_shrunk_to_1ms():
    """窗口缩到 1ms 仍 >=1000：才认定历史真被截断并抛 RuntimeError。"""
    class AlwaysFullApi:
        async def get_order_history(self, symbol, start_ms, end_ms, limit=1000):
            return [_make_order(order_id=str(i)) for i in range(1000)]

        async def get_user_trades(self, symbol, order_id=None, limit=1000):
            return []

    start = datetime(2026, 11, 24, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="history may be truncated"):
        await probe._scan_symbol_range(
            AlwaysFullApi(), "BTCUSDT", start, start + timedelta(milliseconds=1),
            found=[], reservations={}, recorded_owners={},
            deadline=time.monotonic() + 10,
        )


def test_scan_window_days_is_6():
    """12b(a)：逐日 1 天窗口已改为 6 天窗口。"""
    assert probe.SCAN_WINDOW_DAYS == 6
