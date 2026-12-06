"""来源过期必须快速释放旧快照，再有限等待真实新发布。"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from strategies.hrs import acceptance_report as module

@pytest.mark.asyncio
async def test_stale_source_fails_before_expensive_technical_scan(monkeypatch):
 now=datetime(2026,12,6,tzinfo=timezone.utc)
 class Connection:
  @asynccontextmanager
  async def transaction(self,**kw):
   assert kw==dict(isolation='repeatable_read',readonly=True)
   yield
  async def fetchrow(self,sql,*args):
   if 'hrs_equity_segment' in sql:return dict(inception=now-timedelta(days=1),opening_evidence={})
   if 'hrs_loss_gate_state' in sql:return dict(version=1,ledger_state={'as_of':(now-timedelta(seconds=121)).isoformat()})
   raise AssertionError(sql)
 @asynccontextmanager
 async def acquire():yield Connection()
 scan=AsyncMock(side_effect=AssertionError('过期快照不应扫描技术数据'))
 monkeypatch.setattr(module,'require_income_integrity',AsyncMock())
 monkeypatch.setattr(module,'_read_technical_slots',scan)
 result=await module.build_report(SimpleNamespace(pool=SimpleNamespace(acquire=acquire)),as_of=now,account_id='test')
 assert result.get('source_error_code')=='reconciled_source_stale'
 scan.assert_not_awaited()
 assert result['performance_accepted']is False

@pytest.mark.asyncio
async def test_source_wait_covers_next_publication_without_reusing_old_snapshot(monkeypatch):
 clock=[0.0];reads=[]
 blocked=dict(database_snapshot_coherent=False,source_error_type='ValueError',source_error_code='reconciled_source_stale')
 ready=dict(database_snapshot_coherent=True)
 async def build(db):
  reads.append(clock[0]);return ready if clock[0]>=40 else blocked
 async def sleep(seconds):clock[0]+=seconds
 monkeypatch.setattr(module,'build_report',build);monkeypatch.setattr(module,'monotonic',lambda:clock[0]);monkeypatch.setattr(module.asyncio,'sleep',sleep)
 assert await module.build_report_after_ingestion(object(),source_retry_seconds=60,source_retry_interval=10)is ready
 assert reads==[0,10,20,30,40]

@pytest.mark.asyncio
async def test_source_wait_deadline_returns_current_failure(monkeypatch):
 clock=[0.0];blocked=dict(database_snapshot_coherent=False,source_error_type='ValueError',source_error_code='reconciled_source_stale')
 async def sleep(seconds):clock[0]+=seconds
 read=AsyncMock(return_value=blocked)
 monkeypatch.setattr(module,'build_report',read);monkeypatch.setattr(module,'monotonic',lambda:clock[0]);monkeypatch.setattr(module.asyncio,'sleep',sleep)
 assert await module.build_report_after_ingestion(object(),source_retry_seconds=25,source_retry_interval=10)is blocked
 assert clock[0]==25 and read.await_count==4
