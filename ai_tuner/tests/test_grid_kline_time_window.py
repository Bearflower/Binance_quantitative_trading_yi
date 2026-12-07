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
