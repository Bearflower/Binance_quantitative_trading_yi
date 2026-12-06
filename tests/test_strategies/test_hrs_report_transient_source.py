import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from strategies.hrs import acceptance_report as report

@pytest.mark.asyncio
async def test_source_staleness_retries_real_new_snapshots_without_relaxing_120s(monkeypatch):
 blocked=dict(database_snapshot_coherent=False,source_error_type='ValueError',source_error_code='reconciled_source_stale')
 ready=dict(database_snapshot_coherent=True)
 read=AsyncMock(side_effect=[blocked,ready]);sleep=AsyncMock()
 monkeypatch.setattr(report,'build_report',read);monkeypatch.setattr(report.asyncio,'sleep',sleep)
 assert await report.build_report_after_ingestion(object())is ready
 assert read.await_count==2 and sleep.await_args.args==(10.0,)

@pytest.mark.asyncio
@pytest.mark.parametrize('code,expected_calls',[('reconciled_source_stale',13),('reconciled_source_noncausal',1),('equity_archive_parent_hash_mismatch',1),('reconciled_source_stale_or_noncausal',1)])
async def test_persistent_or_unsafe_sources_never_use_old_passing_report(monkeypatch,code,expected_calls):
 blocked=dict(database_snapshot_coherent=False,source_error_type='ValueError',source_error_code=code)
 read=AsyncMock(return_value=blocked);monkeypatch.setattr(report,'build_report',read);monkeypatch.setattr(report.asyncio,'sleep',AsyncMock())
 assert await report.build_report_after_ingestion(object())is blocked and read.await_count==expected_calls

@pytest.mark.asyncio
@pytest.mark.parametrize('elapsed,expected_sleep',[(3,7),(14,1)])
async def test_report_interval_includes_processing_time(monkeypatch,elapsed,expected_sleep):
 import asyncpg
 pool=SimpleNamespace(close=AsyncMock())
 monkeypatch.setenv('DATABASE_URL','postgresql://unused')
 monkeypatch.setattr(asyncpg,'create_pool',AsyncMock(return_value=pool))
 monkeypatch.setattr(report,'build_report_after_ingestion',AsyncMock(return_value={'status':'PENDING'}))
 monkeypatch.setattr(report,'write_report_atomic',lambda *args:None)
 ticks=iter([0,elapsed]);monkeypatch.setattr(report,'monotonic',lambda:next(ticks),raising=False)
 sleeper=AsyncMock(side_effect=RuntimeError('test stop'));monkeypatch.setattr(report.asyncio,'sleep',sleeper)
 with pytest.raises(RuntimeError,match='test stop'):await report._main(SimpleNamespace(interval=10,output='unused'))
 assert sleeper.await_args.args==(expected_sleep,)
 pool.close.assert_awaited_once()
