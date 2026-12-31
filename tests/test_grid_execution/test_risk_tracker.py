from decimal import Decimal

import pytest

from strategies.grid.execution.risk import RiskLimits, RiskStatus, beijing_day
from strategies.grid.execution.risk_tracker import RiskTracker
from strategies.grid.execution.store import DecisionStore, migrate


class FakeRiskExchange:
    def __init__(self, equity="100"):
        self.equity = equity
        self.income_rows = []

    async def account_info(self):
        return {"accountStatus": "NORMAL", "accountEquity": self.equity,
                "totalAvailableBalance": self.equity}

    async def income(self, start_ms, end_ms):
        return list(self.income_rows)

    async def position(self):
        return [{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0"}]


@pytest.mark.asyncio
async def test_fresh_flat_subaccount_bootstraps_verified_day_baseline(tmp_path):
    path = tmp_path / "risk.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    exchange = FakeRiskExchange()
    tracker = RiskTracker(store, exchange, RiskLimits(Decimal("10"), Decimal("20")))
    now = 1_800_000_000_000
    result = await tracker.assess(now)
    assert result.status == RiskStatus.ALLOW
    assert store.latest_equity_checkpoint(beijing_day(now))["baseline_equity"] == "100"
    exchange.equity = "96"
    result = await tracker.assess(now + 60_000)
    assert result.status == RiskStatus.ALLOW
    assert result.daily_loss_usdt == Decimal("4")
    exchange.equity = "90"
    result = await tracker.assess(now + 120_000)
    assert result.status == RiskStatus.EXIT_LOCKED
    assert result.reasons == ("daily_usdt",)
    store.close()


@pytest.mark.asyncio
async def test_transfer_or_missing_baseline_locks(tmp_path):
    path = tmp_path / "risk.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    exchange = FakeRiskExchange()
    exchange.income_rows = [{"incomeType": "TRANSFER", "income": "50",
                             "asset": "USDT", "time": 1_800_000_000_000}]
    tracker = RiskTracker(store, exchange, RiskLimits(Decimal("10"), Decimal("20")))
    assert (await tracker.assess(1_800_000_000_000)).status == RiskStatus.UNKNOWN_LOCKED
    store.close()


# ---------------------------------------------------------------------------
# v6 风险周期（risk_cycle）：峰值按当前周期切分的口径验证
# ---------------------------------------------------------------------------

# 用户事故库中的历史峰值冻结值：旧口径下的全表最大 peak_equity。
LEGACY_PEAK = Decimal("303.35221400")
DAY1 = 1_800_000_000_000  # 2027-01-15 17:20 北京时间


def _seed_day_checkpoint(store, day, *, baseline, equity, peak, observed_ms):
    store.record_equity_checkpoint(day, baseline, equity, peak, observed_ms,
                                   verified=True, transfer_fingerprint="none")


@pytest.mark.asyncio
async def test_without_cycle_historical_peak_still_locks_by_drawdown(tmp_path):
    """旧库（无 risk_cycle 行）：保持旧口径，全表历史最大峰值兜底并触发回撤锁定。"""
    path = tmp_path / "legacy.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    _seed_day_checkpoint(store, beijing_day(DAY1), baseline=Decimal("285"),
                         equity=Decimal("280"), peak=LEGACY_PEAK,
                         observed_ms=DAY1)
    tracker = RiskTracker(store, FakeRiskExchange("280"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(DAY1 + 60_000)
    assert result.status == RiskStatus.EXIT_LOCKED
    assert result.reasons == ("drawdown_usdt",)
    assert result.peak_equity_usdt == LEGACY_PEAK
    store.close()


@pytest.mark.asyncio
async def test_with_cycle_peak_ignores_pre_cycle_history(tmp_path, insert_risk_cycle):
    """有 risk_cycle 后：峰值只看 initial_peak 与该周期 checkpoints，旧历史峰值不回流。"""
    path = tmp_path / "cycle.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    day = beijing_day(DAY1)
    _seed_day_checkpoint(store, day, baseline=Decimal("100"), equity=Decimal("95"),
                         peak=LEGACY_PEAK, observed_ms=DAY1)
    cycle_id = insert_risk_cycle(store, Decimal("100"))
    tracker = RiskTracker(store, FakeRiskExchange("99"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(DAY1 + 60_000)
    # 权益 99 < 旧历史峰值 303.35，但新周期峰值 = max(initial=100, baseline=100)。
    assert result.status == RiskStatus.ALLOW
    assert result.peak_equity_usdt == Decimal("100")
    # 新写入的当日 checkpoint 必须挂到当前周期。
    assert store.latest_equity_checkpoint(day)["cycle_id"] == cycle_id
    store.close()


@pytest.mark.asyncio
async def test_with_cycle_peak_accumulates_from_cycle_checkpoints_only(
        tmp_path, insert_risk_cycle):
    """周期内 checkpoint 推高峰值；跨周期旧峰值永不回流。"""
    path = tmp_path / "cycle-accum.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    day = beijing_day(DAY1)
    _seed_day_checkpoint(store, day, baseline=Decimal("100"), equity=Decimal("99"),
                         peak=LEGACY_PEAK, observed_ms=DAY1)
    insert_risk_cycle(store, Decimal("100"))
    tracker = RiskTracker(store, FakeRiskExchange("105"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    first = await tracker.assess(DAY1 + 60_000)
    # 当前峰值仍是 initial_peak=100；下一峰值（写入 checkpoint）吸收当日权益 105。
    assert first.status == RiskStatus.ALLOW
    assert first.next_peak_equity_usdt == Decimal("105")
    assert store.latest_equity_checkpoint(day)["peak_equity"] == "105"
    # 第二次评估：cycle 内 checkpoint 峰值 105 生效，权益回落 1 不触发锁定。
    exchange = FakeRiskExchange("104")
    tracker = RiskTracker(store, exchange, RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(DAY1 + 120_000)
    assert result.status == RiskStatus.ALLOW
    assert result.peak_equity_usdt == Decimal("105")
    store.close()


@pytest.mark.asyncio
async def test_with_cycle_equity_below_baseline_stays_allow(tmp_path, insert_risk_cycle):
    """同日 equity < baseline：峰值双保险 >= baseline，不出现 peak_below_baseline。"""
    path = tmp_path / "cycle-below.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    day = beijing_day(DAY1)
    _seed_day_checkpoint(store, day, baseline=Decimal("100"), equity=Decimal("99"),
                         peak=LEGACY_PEAK, observed_ms=DAY1)
    insert_risk_cycle(store, Decimal("100"))
    tracker = RiskTracker(store, FakeRiskExchange("98"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(DAY1 + 60_000)
    assert result.status == RiskStatus.ALLOW
    assert "peak_below_baseline" not in result.reasons
    assert result.peak_equity_usdt >= Decimal("100")
    store.close()


@pytest.mark.asyncio
async def test_with_cycle_daily_loss_still_locks_daily_usdt(tmp_path, insert_risk_cycle):
    """新周期不放宽日亏上限：日亏达 15 仍以 daily_usdt 锁定（回撤未达上限不叠加）。"""
    path = tmp_path / "cycle-daily.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    day = beijing_day(DAY1)
    _seed_day_checkpoint(store, day, baseline=Decimal("100"), equity=Decimal("95"),
                         peak=LEGACY_PEAK, observed_ms=DAY1)
    insert_risk_cycle(store, Decimal("100"))
    tracker = RiskTracker(store, FakeRiskExchange("85"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    result = await tracker.assess(DAY1 + 60_000)
    assert result.status == RiskStatus.EXIT_LOCKED
    assert result.reasons == ("daily_usdt",)
    assert result.daily_loss_usdt == Decimal("15")
    store.close()


@pytest.mark.asyncio
async def test_cycle_peak_survives_day_rollover_and_restart(tmp_path, insert_risk_cycle):
    """跨日与模拟重启（新 DecisionStore / RiskTracker 实例）后周期峰值保持。"""
    path = tmp_path / "cycle-rollover.sqlite3"
    migrate(path)
    store = DecisionStore(path)
    tracker = RiskTracker(store, FakeRiskExchange("300"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    assert (await tracker.assess(DAY1)).status == RiskStatus.ALLOW
    cycle_id = insert_risk_cycle(store, Decimal("300"))
    # 当日权益回落：周期内峰值 300 兜底，回撤 10 未达上限 → ALLOW。
    tracker = RiskTracker(store, FakeRiskExchange("290"),
                          RiskLimits(Decimal("15"), Decimal("20")))
    assert (await tracker.assess(DAY1 + 120_000)).status == RiskStatus.ALLOW
    # 跨日（北京时间次日）+ 重启：新 store / tracker 实例。
    store.close()
    store2 = DecisionStore(path)
    tracker2 = RiskTracker(store2, FakeRiskExchange("295"),
                           RiskLimits(Decimal("15"), Decimal("20")))
    day2_now = DAY1 + 24 * 60 * 60 * 1000
    result = await tracker2.assess(day2_now)
    # 峰值保持 300（initial_peak），不因跨日 bootstrap 归零为当日权益 295。
    assert result.status == RiskStatus.ALLOW
    assert result.peak_equity_usdt == Decimal("300")
    day2 = beijing_day(day2_now)
    checkpoint = store2.latest_equity_checkpoint(day2)
    assert checkpoint["cycle_id"] == cycle_id
    store2.close()
