from datetime import datetime, timezone
from decimal import Decimal

import pytest

from strategies.grid.execution.risk import (
    RiskEvidence, RiskLimits, RiskStatus, assess_risk, beijing_day,
)


def _ms(iso):
    return int(datetime.fromisoformat(iso).astimezone(timezone.utc).timestamp() * 1000)


def _evidence(**changes):
    observed = _ms("2026-11-09T12:00:00+08:00")
    values = dict(
        observed_at_ms=observed,
        baseline_day="2026-11-09",
        baseline_equity_usdt=Decimal("1000"),
        peak_equity_usdt=Decimal("1100"),
        equity_usdt=Decimal("1000"),
        baseline_verified=True,
        income_complete=True,
        transfer_count=0,
        income_window_start_ms=_ms("2026-11-09T00:00:00+08:00"),
        income_window_end_ms=observed,
    )
    values.update(changes)
    return RiskEvidence(**values)


def _limits(**changes):
    values = dict(max_daily_loss_usdt=Decimal("40"),
                  max_drawdown_usdt=Decimal("200"))
    values.update(changes)
    return RiskLimits(**values)


def test_beijing_day_boundary_uses_utc_epoch_not_naive_host_time():
    assert beijing_day(_ms("2026-11-08T15:59:59+00:00")) == "2026-11-08"
    assert beijing_day(_ms("2026-11-08T16:00:00+00:00")) == "2026-11-09"


@pytest.mark.parametrize("equity,expected", [
    ("285.01", RiskStatus.ALLOW),
    ("285", RiskStatus.EXIT_LOCKED),
    ("284.99", RiskStatus.EXIT_LOCKED),
])
def test_confirmed_fifteen_usdt_daily_limit_inclusive(equity, expected):
    result = assess_risk(_evidence(baseline_equity_usdt=Decimal("300"),
                                  peak_equity_usdt=Decimal("300"),
                                  equity_usdt=Decimal(equity)),
                         RiskLimits(Decimal("15"), Decimal("30")))
    assert result.status == expected
    assert result.reasons == (() if expected == RiskStatus.ALLOW else ("daily_usdt",))


@pytest.mark.parametrize("equity,expected", [
    ("270.01", RiskStatus.ALLOW),
    ("270", RiskStatus.EXIT_LOCKED),
    ("269.99", RiskStatus.EXIT_LOCKED),
])
def test_confirmed_thirty_usdt_drawdown_limit_inclusive(equity, expected):
    result = assess_risk(_evidence(baseline_equity_usdt=Decimal("270"),
                                  peak_equity_usdt=Decimal("300"),
                                  equity_usdt=Decimal(equity)),
                         RiskLimits(Decimal("15"), Decimal("30")))
    assert result.status == expected
    assert result.reasons == (() if expected == RiskStatus.ALLOW else ("drawdown_usdt",))


def test_percentages_do_not_override_explicit_usdt_limits():
    result = assess_risk(_evidence(baseline_equity_usdt=Decimal("100"),
                                  peak_equity_usdt=Decimal("110"),
                                  equity_usdt=Decimal("90")),
                         RiskLimits(Decimal("15"), Decimal("30")))
    assert result.status == RiskStatus.ALLOW
    assert result.daily_loss_usdt == Decimal("10")
    assert result.drawdown_usdt == Decimal("20")


def test_both_absolute_caps_reported_when_both_reached():
    result = assess_risk(_evidence(baseline_equity_usdt=Decimal("300"),
                                  peak_equity_usdt=Decimal("315"),
                                  equity_usdt=Decimal("285")),
                         RiskLimits(Decimal("15"), Decimal("30")))
    assert result.status == RiskStatus.EXIT_LOCKED
    assert result.reasons == ("daily_usdt", "drawdown_usdt")


@pytest.mark.parametrize("changes", [
    {"income_complete": False},
    {"baseline_verified": False},
    {"transfer_count": 1},
    {"income_window_start_ms": None},
    {"income_window_end_ms": None},
    {"income_window_start_ms": _ms("2026-11-09T00:00:01+08:00")},
    {"income_window_end_ms": _ms("2026-11-09T11:59:59+08:00")},
    {"baseline_day": "2026-11-08"},
    {"equity_usdt": None},
    {"peak_equity_usdt": None},
])
def test_missing_or_transfer_evidence_locks_openings(changes):
    result = assess_risk(_evidence(**changes), _limits())
    assert result.status == RiskStatus.UNKNOWN_LOCKED


def test_safe_risk_updates_peak_without_mutating_baseline():
    result = assess_risk(_evidence(equity_usdt=Decimal("1120")), _limits())
    assert result.status == RiskStatus.ALLOW
    assert result.next_peak_equity_usdt == Decimal("1120")
    assert result.daily_loss_usdt == Decimal("0")


def test_limits_must_be_explicit_positive():
    with pytest.raises(ValueError):
        RiskLimits(Decimal("0"), Decimal("200"))
