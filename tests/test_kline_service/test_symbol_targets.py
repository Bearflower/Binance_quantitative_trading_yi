"""固定业务标的与动态注册标的统一目标管理测试。

覆盖：
- 固定标的始终独立于 registry（取消/过期不影响固定标的）；
- 动态注册标的按 active 且未过期计算，取消/过期即退出订阅与对账清单；
- 已退役标的历史表保留（读路径「表已存在」仍可读，写路径白名单拒绝新增采集）；
- scheduler 对账清单每次实时计算，registry 刷新同步更新 WS 订阅集合；
- reconcile_all 分别统计核心/动态失败；
- 巡检对账摘要分别报告核心与动态失败。
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.kline_service.models.registered_symbol import RegisteredSymbolConfig


@pytest.fixture
def collector():
    from services.kline_service.core.collector import KlineCollector
    return KlineCollector(binance_client=MagicMock(), db=MagicMock())


def _cfg(symbol, intervals, *, status="active", days=10):
    now = datetime.now()
    return RegisteredSymbolConfig(
        id=1, symbol=symbol, intervals=intervals,
        registered_at=now, expires_at=now + timedelta(days=days),
        duration_days=days, priority="normal", status=status,
        created_by="test", updated_at=now,
    )


def _settings(fixed="BTCUSDT,ETHUSDT", intervals="15m,1h"):
    return SimpleNamespace(
        fixed_symbols_list=[s for s in fixed.split(",") if s],
        intervals_list=[i for i in intervals.split(",") if i],
    )


def test_fixed_pairs_independent_of_registry():
    from services.kline_service.core import targets
    settings = _settings()
    assert targets.reconcile_pairs(settings, None) == [
        ("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("ETHUSDT", "15m"), ("ETHUSDT", "1h"),
    ]
    assert targets.is_fixed("btcusdt", settings) is True
    assert targets.is_fixed("INTCUSDC", settings) is False


def test_dynamic_registration_validity_and_expiry_excluded_from_targets():
    from services.kline_service.core import targets
    settings = _settings()
    registry = MagicMock()
    active = _cfg("INTCUSDC", ["1h"], days=10)
    registry.get_active_symbols.return_value = [active]
    assert ("INTCUSDC", "1h") in targets.reconcile_pairs(settings, registry)
    symbols, intervals = targets.stream_subscription(settings, registry)
    assert symbols == ["BTCUSDT", "ETHUSDT", "INTCUSDC"]
    assert intervals == ["15m", "1h"]

    # 注册取消/过期后不再出现在 registry active 中 → WS 订阅与对账清单同步移除
    registry.get_active_symbols.return_value = []
    assert ("INTCUSDC", "1h") not in targets.reconcile_pairs(settings, registry)
    symbols, intervals = targets.stream_subscription(settings, registry)
    assert symbols == ["BTCUSDT", "ETHUSDT"]
    assert intervals == ["15m", "1h"]


def test_dynamic_registration_past_expiry_is_not_active():
    # 模型层：expires_at 到期即 is_expired，registry.get_active_symbols 不计入
    expired = _cfg("MUUSDC", ["1h"]).model_copy(
        update={"expires_at": datetime.now() - timedelta(days=1)})
    assert expired.is_expired() is True


def test_registry_failure_keeps_last_good_and_marks_evidence_degraded():
    from services.kline_service.core import targets
    settings = _settings()
    registry = MagicMock()
    registry.get_active_symbols.return_value = [_cfg("INTCUSDC", ["1h"])]
    resolver = targets.TargetResolver(settings)
    pairs, healthy = resolver.resolve(registry)
    assert healthy is True
    assert ("INTCUSDC", "1h") in pairs

    # 第一次失败：保留最近可信动态目标（INTCUSDC 不静默停采），但标记证据不足
    registry.get_active_symbols.side_effect = RuntimeError("db down")
    pairs, healthy = resolver.resolve(registry)
    assert healthy is False
    assert resolver.degraded is True
    assert resolver.last_source == "cached_last_good"
    assert "db down" in resolver.last_error
    assert ("INTCUSDC", "1h") in pairs and ("BTCUSDT", "1h") in pairs

    # 无历史缓存时：仅固定标的兜底，仍必须返回 healthy=False 并明确来源
    fresh = targets.TargetResolver(settings)
    pairs, healthy = fresh.resolve(registry)
    assert healthy is False
    assert fresh.degraded is True and fresh.last_source == "fixed_only_degraded"
    assert all(s in {"BTCUSDT", "ETHUSDT"} for s, _ in pairs)

    # 纯函数遇到读取异常必须抛出可识别错误，不得静默返回空集
    with pytest.raises(targets.RegistryReadError):
        targets.reconcile_pairs(settings, registry)


@pytest.mark.asyncio
async def test_scheduler_reconcile_pairs_recomputed_after_registry_refresh():
    from services.kline_service.core.scheduler import TaskScheduler
    from shared.core.config import settings as mock_settings

    scheduler = TaskScheduler(collector=AsyncMock())
    stream = MagicMock()
    scheduler.attach_stream(stream)
    active = [_cfg("INTCUSDC", ["1h"])]
    registry = MagicMock()
    registry.get_active_symbols.return_value = active
    with patch.object(mock_settings, "fixed_symbols_list", ["BTCUSDT", "ETHUSDT"]), \
         patch.object(mock_settings, "intervals_list", ["15m", "1h"]), \
         patch("services.kline_service.core.scheduler.registry", registry):
        expected_with_dynamic = [
            ("BTCUSDT", "15m"), ("BTCUSDT", "1h"),
            ("ETHUSDT", "15m"), ("ETHUSDT", "1h"),
            ("INTCUSDC", "1h"),
        ]
        expected_fixed = [
            ("BTCUSDT", "15m"), ("BTCUSDT", "1h"),
            ("ETHUSDT", "15m"), ("ETHUSDT", "1h"),
        ]
        pairs = scheduler.current_reconcile_pairs()
        assert pairs == expected_with_dynamic
        scheduler.sync_stream_subscription()
        stream.subscribe_pairs.assert_called_with(expected_with_dynamic)

        # 注册取消后：对账清单与精确订阅集合立即不再包含该标的，且不抛白名单错误
        registry.get_active_symbols.return_value = []
        pairs = scheduler.current_reconcile_pairs()
        assert pairs == expected_fixed
        scheduler.sync_stream_subscription()
        stream.subscribe_pairs.assert_called_with(expected_fixed)
        scheduler.collector.reconcile_all = AsyncMock()
        await scheduler._reconcile_gaps()
        call = scheduler.collector.reconcile_all.call_args
        assert call.args[0] == expected_fixed
        assert call.kwargs["evidence_ok"] is True

        # 注册表读取失败：沿用最近可信固定目标（缓存为空），标记 evidence_ok=False 告警
        registry.get_active_symbols.side_effect = RuntimeError("db down")
        await scheduler._reconcile_gaps()
        call = scheduler.collector.reconcile_all.call_args
        assert call.args[0] == expected_fixed
        assert call.kwargs["evidence_ok"] is False
        assert "db down" in call.kwargs["evidence_detail"]
        scheduler.sync_stream_subscription()
        stream.subscribe_pairs.assert_called_with(expected_fixed)


@pytest.mark.asyncio
async def test_reconcile_all_splits_core_and_dynamic_failures(collector):
    # ETHUSDT 属于固定标的 → 核心失败；INTCUSDC 属于动态标的 → 动态失败
    collector.backfill_gap = AsyncMock(side_effect=[
        {"gap_bars": 0, "inserted": 0},
        RuntimeError("symbol 不在白名单：INTCUSDC"),
    ])
    summary = await collector.reconcile_all([("ETHUSDT", "1h"), ("INTCUSDC", "1h")])
    assert summary["checked"] == 2
    assert summary["failed"] == 1
    assert summary["failed_core"] == 0
    assert summary["failed_dynamic"] == 1
    assert summary["core_checked"] == 1 and summary["dynamic_checked"] == 1

    collector.backfill_gap = AsyncMock(side_effect=[
        RuntimeError("boom"),
        RuntimeError("symbol 不在白名单：INTCUSDC"),
    ])
    summary = await collector.reconcile_all([("BTCUSDT", "1h"), ("INTCUSDC", "1h")])
    assert summary["failed_core"] == 1 and summary["failed_dynamic"] == 1
    assert summary["core_failures"][0].startswith("BTCUSDT")
    assert summary["dynamic_failures"][0].startswith("INTCUSDC")


def test_inspection_reports_core_and_dynamic_separately(monkeypatch):
    from ai_tuner.ops import morning_split as m

    payload = dict(
        checked=140, backfilled=4, filled_bars=20, failed=2,
        failed_core=0, failed_dynamic=2, core_checked=116, dynamic_checked=24,
        core_failures=[], dynamic_failures=["INTCUSDC 1h: TableNameValidationError"],
        evidence_ok=True,
    )
    class Fake:
        @staticmethod
        def run(*a, **k):
            import subprocess
            return subprocess.CompletedProcess(['docker'], 0, m.json.dumps(payload), '')
    monkeypatch.setattr(m.subprocess, 'run', Fake.run)
    ok, text = m.kline_reconcile_summary()
    assert not ok
    assert '核心标的失败 0 组' in text
    assert '动态注册标的失败 2 组' in text
    assert '动态注册标的回补失败 2 组' in text
    assert '核心标的回补失败' not in text
    assert 'INTCUSDC 1h' in text

    payload.update(failed=0, failed_dynamic=0, dynamic_failures=[])
    ok, text = m.kline_reconcile_summary()
    assert ok
    assert '核心标的失败 0 组' in text and '动态注册标的失败 0 组' in text


@pytest.mark.asyncio
async def test_real_registry_refresh_failure_is_not_a_healthy_cached_read(monkeypatch):
    from services.kline_service.core.registry import SymbolRegistry
    from services.kline_service.core import targets

    reg = object.__new__(SymbolRegistry)
    reg.__init__()
    cfg = _cfg("INTCUSDC", ["1h"])
    fetch = AsyncMock(side_effect=[[cfg], RuntimeError("offline"), []])
    monkeypatch.setattr(reg, "_fetch_active_configs", fetch)
    resolver = targets.TargetResolver(_settings())
    await reg.initialize()
    original, ok = resolver.resolve(reg)
    assert ok and ("INTCUSDC", "1h") in original
    await reg.refresh_active()
    assert resolver.resolve(reg) == (original, False)
    assert resolver.last_error
    await reg.refresh_active()
    assert resolver.resolve(reg) == (sorted(targets.fixed_pairs(_settings())), True)
    assert resolver.last_error is None
