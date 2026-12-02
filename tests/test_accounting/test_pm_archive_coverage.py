"""Explicit historical classic-endpoint provenance cannot spill past PM cutover."""
import pytest
from shared.accounting.account_cutover import INCOME_SOURCES,FILL_SOURCES,coverage_watermark

@pytest.mark.parametrize('sources,source',[(INCOME_SOURCES,'fapi/pm-archive-income'),(FILL_SOURCES,'fapi/pm-archive-userTrades')])
def test_archive_source_covers_pm_only(sources,source,monkeypatch):
    monkeypatch.setenv('TRADE_ACCOUNT_ID','main');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','2000')
    kind='FUNDING_FEE' if sources is INCOME_SOURCES else None
    pair=None if kind else 'TRADFIUSDT'
    row=dict(source=source,account_id='main',income_type=kind,symbol=pair,window_start_ms=1000,covered_until_ms=1999,page_complete=True,request_status='ok')
    assert coverage_watermark([row],'main',1000,2000,sources,kind,pair)==2000
    assert coverage_watermark([row],'main',2000,3000,sources,kind,pair)==2000


def test_unconfigured_or_other_account_archive_is_not_pm_proof(monkeypatch):
    monkeypatch.delenv('BINANCE_CLASSIC_CUTOVER_MS',raising=False)
    row=dict(source='fapi/pm-archive-income',account_id='main',income_type='FUNDING_FEE',symbol=None,window_start_ms=1000,covered_until_ms=1999,page_complete=True,request_status='ok')
    assert coverage_watermark([row],'main',1000,2000,INCOME_SOURCES,'FUNDING_FEE',None)==1000
    monkeypatch.setenv('TRADE_ACCOUNT_ID','another');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','2000')
    assert coverage_watermark([row],'main',1000,2000,INCOME_SOURCES,'FUNDING_FEE',None)==1000


def test_adjacent_closed_archive_pages_join_without_a_fabricated_millisecond_gap(monkeypatch):
    monkeypatch.setenv('TRADE_ACCOUNT_ID','main');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','4000')
    base=dict(source='fapi/pm-archive-income',account_id='main',income_type='FUNDING_FEE',symbol=None,page_complete=True,request_status='ok')
    rows=[dict(base,window_start_ms=1000,covered_until_ms=1999),dict(base,window_start_ms=2000,covered_until_ms=3999)]
    assert coverage_watermark(rows,'main',1000,4000,INCOME_SOURCES,'FUNDING_FEE',None)==4000
