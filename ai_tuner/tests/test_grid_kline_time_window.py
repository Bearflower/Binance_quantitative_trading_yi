"""Use Beijing business weeks against UTC-naive stored exchange candles."""
from datetime import datetime,timedelta,timezone
from unittest.mock import AsyncMock,MagicMock
from zoneinfo import ZoneInfo
import pytest
from ai_tuner.adapters.grid_adapter import GridAdapter


@pytest.mark.asyncio
async def test_beijing_week_queries_utc_storage_and_accepts_complete_167_hour_window():
    start=datetime(2026,11,30);end=datetime(2026,12,6,23)
    utc_start=datetime(2026,11,29,16);utc_end=datetime(2026,12,6,15)
    rows=[dict(open_time=utc_start+timedelta(hours=i),open_price=100,high_price=102,low_price=99,close_price=101,volume=10) for i in range(167)]
    async def fetch(query,left,right):
        assert (left,right)==(utc_start,utc_end)
        return rows
    db=MagicMock();db.fetch_all=AsyncMock(side_effect=fetch)
    adapter=GridAdapter(db)
    bars=await adapter._fetch_klines_from_pg(start,end)
    assert len(bars)==167 and adapter._covers_hours(bars,start,end)
    assert bars[0]['open_time']==utc_start.replace(tzinfo=timezone.utc)
    # The same instant expressed in UTC must select the same rows.
    assert adapter._covers_hours(bars,utc_start.replace(tzinfo=timezone.utc),utc_end.replace(tzinfo=timezone.utc))
    assert not adapter._covers_hours(bars[:-1],start,end)


@pytest.mark.asyncio
async def test_warmup_uses_same_utc_mapping_and_complete_pg_avoids_latest_fallback(monkeypatch):
    start=datetime(2026,11,30);end=start+timedelta(hours=167)
    utc_start=datetime(2026,11,29,16)
    db=MagicMock()
    async def fetch(query,left,right):
        assert left==utc_start and right==utc_start+timedelta(hours=167)
        return [dict(open_time=left+timedelta(hours=i),open_price=100,high_price=102,low_price=99,close_price=101,volume=10) for i in range(167)]
    db.fetch_all=AsyncMock(side_effect=fetch);adapter=GridAdapter(db)
    monkeypatch.setattr(adapter,'_fetch_klines',AsyncMock(side_effect=AssertionError('complete PG must be used')))
    bars=await adapter._fetch_klines_for_backtest(start,end,['ETHUSDT'])
    assert len(bars)==167
    adapter._fetch_klines.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_collection_never_reuses_prior_week_or_other_symbol(monkeypatch):
    adapter = GridAdapter(MagicMock())
    adapter._comparison_input = (['old'], object())
    monkeypatch.setattr(adapter, '_read_config', MagicMock(side_effect=ValueError('unavailable')))
    await adapter.collect()
    assert adapter._comparison_input is None
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(adapter, '_fetch_klines_from_pg', fetch)
    monkeypatch.setattr(adapter, '_get_kline_service_url', lambda: None)
    assert not await adapter._fetch_klines_for_backtest(datetime(2026, 12, 7),
                                                       datetime(2026, 12, 14), ['BTCUSDT'])
    fetch.assert_not_awaited()


def test_first_bad_grid_hour_in_utc_for_166_of_167_and_duplicate():
    start = datetime(2026, 12, 7)
    end = start + timedelta(hours=167)
    left = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    rows = [dict(open_time=left + timedelta(hours=i)) for i in range(167)]
    assert GridAdapter._first_bad_hour(rows, start, end) is None
    assert GridAdapter._first_bad_hour(rows[:-1], start, end) == left + timedelta(hours=166)
    rows[50] = rows[49]
    assert GridAdapter._first_bad_hour(rows, start, end) == left + timedelta(hours=50)
    rows.pop(50)
    assert GridAdapter._first_bad_hour(rows, start, end) == left + timedelta(hours=50)
