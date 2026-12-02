"""Restore native precision without overwriting old facts or inventing API provenance."""
from datetime import datetime,timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from scripts.restore_pm_archive import missing_facts, persist_plan
from scripts.export_execution_facts import _parse_fill_row,_parse_income_row


def fill():
    return _parse_fill_row('main',dict(symbol='ABCUSDT',id=1,orderId=2,side='BUY',qty='2',price='10',quoteQty='20',commission='0.01',commissionAsset='USDT',realizedPnl='1',time=2001),'fapi/pm-archive-userTrades')


def stored():
    return dict(account_id='main',symbol='ABCUSDT',trade_id=1,order_id=2,side='BUY',qty=Decimal('2'),price=Decimal('10'),quote_qty=Decimal('20'),commission=Decimal('.01'),commission_asset='USDT',realized_pnl=Decimal('1'),trade_time_utc=datetime.fromtimestamp(2.001,timezone.utc))


def test_equal_fact_is_preserved_and_missing_fact_is_inserted():
    assert missing_facts([fill()],[stored()],'fill')==[]
    assert missing_facts([fill()],[],'fill')==[fill()]


@pytest.mark.parametrize('field,value',[('qty',Decimal('3')),('order_id',9),('trade_time_utc',datetime.fromtimestamp(2,timezone.utc)),('commission_asset','BNB')])
def test_existing_identity_amount_or_native_millisecond_conflict_blocks(field,value):
    with pytest.raises(ValueError):missing_facts([fill()],[{**stored(),field:value}],'fill')


@pytest.mark.asyncio
async def test_facts_and_raw_evidence_precede_every_complete_cursor():
    events=[]
    async def incomes(rows):events.append('income')
    async def fills(rows):events.append('fill')
    async def raws(queries):events.append('raw')
    async def cursor(row):events.append('cursor');assert row.source.startswith('fapi/pm-archive-')
    sink=SimpleNamespace(upsert_income=incomes,upsert_fills=fills,save_cursor=cursor)
    db=SimpleNamespace(execute_transaction=raws)
    fact=fill()
    plan=dict(missing_income=[],missing_fills=[fact],raw_queries=[('raw',())],cursors=[SimpleNamespace(source='fapi/pm-archive-userTrades')])
    await persist_plan(sink,db,plan)
    assert events.index('raw')<events.index('cursor') and events.index('fill')<events.index('cursor')


@pytest.mark.asyncio
async def test_native_pages_keep_ms_and_distinct_fapi_archive_provenance(tmp_path):
    from tests.test_accounting.test_pm_archive_proof import bundle,UID_HASH,CUTOVER,TIME,native_fill,native_income
    from shared.accounting.pm_archive_proof import load_proof
    from scripts.restore_pm_archive import collect_pages
    proof=load_proof(tmp_path,bundle(tmp_path),'main',UID_HASH,CUTOVER)
    class Client:
        async def _request(self,method,path,params,*,signed):
            assert method=='GET' and signed
            if not params['startTime']<=TIME<=params['endTime']:return []
            if path=='/fapi/v1/userTrades':return [native_fill()]
            return [native_income()] if params['incomeType']=='SPECIAL_FUNDING_FEE' else []
    fills,incomes,cursors,raws=await collect_pages(Client(),proof,'main')
    assert len(fills)==len(incomes)==1
    assert fills[0].trade_time_ms==incomes[0].event_time_ms==TIME
    assert all(c.source.startswith('fapi/pm-archive-') and c.page_complete for c in cursors)
    assert any(args[1]=='pm_archive_page' for _,args in raws)


@pytest.mark.asyncio
async def test_dividend_prefix_is_verified_without_claiming_older_core_fill_coverage(tmp_path):
    import json,hashlib
    from tests.test_accounting.test_pm_archive_proof import bundle,UID_HASH,CUTOVER,TIME,native_income
    from shared.accounting.pm_archive_proof import load_proof
    from scripts.restore_pm_archive import collect_pages
    bundle(tmp_path);path=tmp_path/'manifest.json';payload=json.loads(path.read_text());payload['core_start_ms']=1795536000000
    raw=json.dumps(payload).encode();path.write_bytes(raw)
    proof=load_proof(tmp_path,hashlib.sha256(raw).hexdigest(),'main',UID_HASH,CUTOVER)
    class Client:
        async def _request(self,method,path,params,*,signed):
            assert path=='/fapi/v1/income'
            return [native_income()] if params['incomeType']=='SPECIAL_FUNDING_FEE' and params['startTime']<=TIME<=params['endTime'] else []
    fills,incomes,cursors,_=await collect_pages(Client(),proof,'main')
    assert not fills and len(incomes)==1
    assert min(c.window_start_ms for c in cursors if c.income_type=='SPECIAL_FUNDING_FEE')==payload['start_ms']
    assert all(c.window_start_ms>=payload['core_start_ms'] for c in cursors if c.income_type!='SPECIAL_FUNDING_FEE')
