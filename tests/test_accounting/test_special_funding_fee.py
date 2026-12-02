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
