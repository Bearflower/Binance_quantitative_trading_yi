"""Grid tuning must consume owned exchange fills across the PM/classic cutover."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from ai_tuner.adapters.grid_adapter import GridAdapter


@pytest.mark.asyncio
async def test_weekly_fill_query_uses_account_allowlist_and_beijing_boundaries(monkeypatch):
    monkeypatch.delenv("GRID_TUNER_ACCOUNT_IDS", raising=False)
    db = type("DB", (), {"fetch_all": AsyncMock(return_value=[])})()
    await GridAdapter(db)._query_weekly_trades(datetime(2026, 11, 23), datetime(2026, 11, 30))
    query, accounts, start, end = db.fetch_all.call_args.args
    assert "trading.execution_fact_fill" in query
    assert accounts == ["grid_pm_ethusdt_01", "grid_pm_ethusdt_01:classic"]
    assert start == datetime(2026, 11, 22, 16, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 29, 16, tzinfo=timezone.utc)
    assert "PM_USER_TRADES" in query and "FAPI_USER_TRADES" in query


@pytest.mark.asyncio
async def test_explicit_accounts_do_not_expand_into_other_wallets(monkeypatch):
    monkeypatch.setenv("GRID_TUNER_ACCOUNT_IDS", " dedicated:classic ")
    db = type("DB", (), {"fetch_all": AsyncMock(return_value=[])})()
    start, end = datetime(2026, 11, 23, tzinfo=timezone.utc), datetime(2026, 11, 30, tzinfo=timezone.utc)
    await GridAdapter(db)._query_weekly_trades(start, end)
    assert db.fetch_all.call_args.args[1:] == (["dedicated:classic"], start, end)


@pytest.mark.asyncio
async def test_unverified_fill_rejects_week_instead_of_silently_dropping_it():
    db = type("DB", (), {"fetch_all": AsyncMock(return_value=[{"verified": False}])})()
    with pytest.raises(ValueError, match="核验"):
        await GridAdapter(db)._query_weekly_trades(datetime(2026, 11, 23), datetime(2026, 11, 30))


@pytest.mark.asyncio
async def test_empty_account_allowlist_fails_before_query(monkeypatch):
    monkeypatch.setenv("GRID_TUNER_ACCOUNT_IDS", " , ")
    db = type("DB", (), {"fetch_all": AsyncMock()})()
    with pytest.raises(ValueError, match="账户"):
        await GridAdapter(db)._query_weekly_trades(datetime(2026, 11, 23), datetime(2026, 11, 30))
    db.fetch_all.assert_not_awaited()


def test_owned_partial_fills_are_counted_individually_without_distribution_crash():
    adapter = GridAdapter(None)
    fills = [
        {"symbol": "ETHUSDT", "side": "SELL", "profit": Decimal("0.1552")},
        {"symbol": "ETHUSDT", "side": "SELL", "profit": Decimal("-0.0215")},
    ]
    metrics = adapter._calc_performance(fills)
    assert metrics.total_trades == 2
    assert metrics.total_pnl == pytest.approx(0.1337)
    assert adapter._calc_distribution(fills).symbol_distribution == {"ETHUSDT": 2}


@pytest.mark.asyncio
async def test_failed_real_evidence_cannot_fall_back_to_simulation(monkeypatch):
    from ai_tuner.adapters.grid_adapter import GridEvidenceError
    db = type("DB", (), {"fetch_all": AsyncMock(side_effect=RuntimeError("database unavailable"))})()
    adapter = GridAdapter(db)
    monkeypatch.setattr(adapter, "_read_config", lambda: {})
    adapter._simulate = AsyncMock()
    with pytest.raises(GridEvidenceError):
        await adapter.collect()
    adapter._simulate.assert_not_awaited()
