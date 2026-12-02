"""TradFi dividend funding is a real economic expense, distinct from a transfer."""
from datetime import datetime,timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from shared.accounting.economic_ledger import build_economic_report,coverage_gaps,add_mode_segments
from shared.accounting.published_report import coverage_cutoff
from shared.accounting.report_reader import read_monthly_economic_report
from scripts.collect_execution_facts import INCOME_TYPES as COLLECTED

START=int(datetime(2026,11,1,tzinfo=timezone.utc).timestamp()*1000)
END=int(datetime(2026,12,1,tzinfo=timezone.utc).timestamp()*1000)


def event():
    return dict(account_id='main',tran_id=303,symbol='TRADFIUSDT',
                income_type='SPECIAL_FUNDING_FEE',income=Decimal('-0.12345678'),asset='USDT',
                trade_id=None,event_time_utc=datetime.fromtimestamp(1795482001.024,timezone.utc))


def cursors():
    return [dict(source='um/income',account_id='main',income_type=k,symbol=None,
                 window_start_ms=START,covered_until_ms=END,page_complete=True,request_status='ok')
            for k in ('REALIZED_PNL','COMMISSION','FUNDING_FEE')]


def test_collector_requests_dividend_funding_stream():
    assert 'SPECIAL_FUNDING_FEE' in COLLECTED


def test_dividend_funding_changes_account_net_and_funding_but_keeps_unknown_owner_unassigned():
    report=build_economic_report([], [event()], [])
    assert Decimal(report['account_usdt_total'])==Decimal('-0.12345678')
    assert Decimal(report['account_components']['funding_usdt'])==Decimal('-0.12345678')
    assert report['unattributed'][0]['reason']=='funding_owner_unproven'


def test_matching_reviewed_dividend_funding_receipt_is_part_of_strategy_and_mode_net():
    income=event();receipt={**income,'strategy':'btc_eth_aggressive','reviewed_by':'operator',
                            'evidence':{'native_income_id':str(income['tran_id'])}}
    report=build_economic_report([], [income], [], [receipt])
    assert report['unattributed_count']==0
    assert Decimal(report['by_strategy']['btc_eth_aggressive']['funding_usdt'])==income['income']
    report.update(start_ms=START,end_ms=END)
    add_mode_segments(report,1795582464000)
    assert Decimal(report['mode_segments'][0]['account_components']['funding_usdt'])==income['income']


def test_three_old_income_streams_do_not_certify_a_post_dividend_window():
    assert 'income:SPECIAL_FUNDING_FEE' in coverage_gaps(cursors(),'main',START,END,set())
    assert coverage_cutoff(cursors(),'main',START,END)==START


def test_pre_introduction_history_does_not_require_a_nonexistent_dividend_stream():
    start,end=1000,2000
    old=[{**r,'window_start_ms':start,'covered_until_ms':end} for r in cursors()]
    assert coverage_gaps(old,'main',start,end,set())==[]
    assert coverage_cutoff(old,'main',start,end)==end


@pytest.mark.asyncio
async def test_monthly_reader_fetches_dividend_funding_with_other_economic_events():
    db=SimpleNamespace(fetch_all=AsyncMock(return_value=[]))
    await read_monthly_economic_report(db,'main',START,END)
    assert 'SPECIAL_FUNDING_FEE' in db.fetch_all.call_args_list[0].args[-1]


def test_reconciliation_reads_dividend_events_instead_of_dropping_them():
    from scripts.reconcile_income_attribution import _INCOME_SQL
    assert 'SPECIAL_FUNDING_FEE' in _INCOME_SQL


def test_dashboard_symbol_funding_includes_dividend_cost(monkeypatch):
    from dashboard.backend.services.exchange_ledger import ExchangeLedgerDashboardMixin
    service=ExchangeLedgerDashboardMixin()
    monkeypatch.setattr(service,'_ledger_metadata',lambda _: {})
    report=dict(events=[dict(asset='USDT',strategy='btc_eth',symbol='TRADFIUSDT',income_type='SPECIAL_FUNDING_FEE',amount='-.12345678')],strategy_attribution_complete=True)
    row=service._symbol_projections(report,'btc_eth')[0]
    assert row['funding']==row['total_pnl']=='-0.12345678'


@pytest.mark.asyncio
async def test_classic_risk_reads_dividend_as_economic_cost():
    from ai_tuner.monitor.classic_account_risk import native_income_window,ECONOMIC_TYPES
    at=1795482001024
    native=dict(incomeType='SPECIAL_FUNDING_FEE',income='-.12345678',asset='USDT',time=at,tranId=303)
    client=SimpleNamespace(_request=AsyncMock(return_value=[native]))
    assert await native_income_window(client,at-1000,at+1000)==[native]
    assert native['incomeType'] in ECONOMIC_TYPES


def test_existing_sampling_exception_scope_stays_exact_and_bounded():
    from ai_tuner.monitor.sampling_gap_acceptance import sampling_exceptions
    from datetime import timedelta
    boundary=datetime(2026,11,30,tzinfo=timezone.utc)
    start=int(boundary.timestamp()*1000)
    p=SimpleNamespace(accepted_through=boundary,payload={})
    assert sampling_exceptions(p)==()
    p.payload=dict(effective_at=(boundary+timedelta(hours=1)).isoformat(),classic_sampling_gap_exceptions=[dict(start_ms=start,end_ms=start+600000)])
    assert sampling_exceptions(p)==((start,start+600000),)
    p.payload['classic_sampling_gap_exceptions'][0]['end_ms']=start+3600001
    with pytest.raises(ValueError,match='sampling_exception_scope_invalid'):sampling_exceptions(p)
