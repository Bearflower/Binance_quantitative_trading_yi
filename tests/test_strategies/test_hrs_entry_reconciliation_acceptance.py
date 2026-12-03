"""A late, original entry identity can recover budget evidence, never protection success."""
import copy
from datetime import timedelta
import pytest
from strategies.hrs.decision_capture import canonical_payload
from strategies.hrs.acceptance_report import _engineering_checks
from tests.test_strategies.test_hrs_min_order_acceptance import floor_evidence,CLIENT
from tests.test_strategies.test_hrs_acceptance_report import event,ACCOUNT,START,NOW


def sources():
    life,rows,archives=floor_evidence()
    original=next(r for r in rows if r['kind']=='order_execution_result')
    original['event_time']=START+timedelta(minutes=4)
    original['available_at']=original['event_time']
    original['payload']={'operation':'execute_short','outcome':{'order':None,'order_filled':False,'protection_complete':False,'filled_quantity':0}}
    original['payload_sha256']=canonical_payload(original['payload'])[1]
    observed=event('r','exchange_entry_reconciliation',START,dict(version='hrs_exchange_entry_v1',account_id=ACCOUNT,signal_id=7,
        order=dict(symbol='S',orderId=1,clientOrderId=CLIENT,side='SELL',status='FILLED',executedQty='23',reduceOnly=False,
                   updateTime=int(START.timestamp()*1000))),'S')
    observed['available_at']=START+timedelta(minutes=20)
    observed['recorded_at']=observed['available_at']+timedelta(seconds=1)
    rows.append(observed)
    return life,rows,archives,observed


def result(life,rows,archives,through=NOW):
    return _engineering_checks(life,rows,through,ACCOUNT,budget_source_archives=archives)


def test_late_entry_reconciliation_recovers_the_original_budget_but_reports_failed_protection():
    life,rows,archives,_=sources();before=copy.deepcopy(rows)
    checks=result(life,rows,archives)
    assert checks['budget']['status']=='RECONCILED'
    assert checks['protection_quantity_and_price']['status']=='FAILED'
    assert checks['protection_quantity_and_price']['reason']=='execution_reported_protection_incomplete'
    assert checks['exit_role_reconciliation']['status']!='RECONCILED'
    assert rows==before


def test_original_entry_reconciliation_is_in_the_financial_source_query():
    from strategies.hrs import acceptance_report as module
    assert 'exchange_entry_reconciliation' in getattr(module,'LIFECYCLE_EVIDENCE_SQL','')


@pytest.mark.parametrize('field,value',[('account_id','another-account'),('version','unknown'),('side','BUY'),
    ('executedQty','24'),('reduceOnly',True),('reduceOnly',0),('orderId',True),('clientOrderId',True),('status','NEW'),('updateTime',1)])
def test_late_entry_identity_cannot_bypass_account_side_size_and_time_checks(field,value):
    life,rows,archives,row=sources()
    target=row['payload'] if field in ('account_id','version') else row['payload']['order']
    target[field]=value;row['payload_sha256']=canonical_payload(row['payload'])[1]
    assert result(life,rows,archives)['budget']['status']!='RECONCILED'


def test_late_reconciliation_is_not_available_at_the_historical_close():
    life,rows,archives,_=sources()
    assert result(life,rows,archives,START+timedelta(minutes=5))['budget']['status']!='RECONCILED'


def test_reconciliation_recorded_after_the_read_cutoff_is_not_a_current_source():
    life,rows,archives,row=sources();row['recorded_at']=NOW+timedelta(seconds=1)
    assert result(life,rows,archives)['budget']['status']!='RECONCILED'


@pytest.mark.asyncio
async def test_budget_parent_lookup_uses_the_same_late_entry_identity(monkeypatch):
    from strategies.hrs import acceptance_report as module
    life,rows,archives,_=sources();calls=[]
    async def bounded(connection,query,*args,**kwargs):
        calls.append(args)
        for archive in archives:yield dict(archive)
    monkeypatch.setattr(module,'_bounded_source_rows',bounded)
    found=await module._read_budget_sources(object(),{'samples':[life]},rows,ACCOUNT,NOW)
    assert found==archives and calls


def test_failure_in_the_opposite_direction_does_not_mark_this_protection_as_failed():
    life,rows,archives,_=sources()
    row=next(r for r in rows if r['kind']=='order_execution_result')
    row['payload']['operation']='execute_long'
    row['payload_sha256']=canonical_payload(row['payload'])[1]
    assert result(life,rows,archives)['protection_quantity_and_price']['status']!='FAILED'


@pytest.mark.parametrize('missing',[False,True])
def test_late_reconciliation_requires_an_actual_recorded_time(missing):
    life,rows,archives,row=sources()
    row['recorded_at']=None
    if missing:row.pop('recorded_at')
    assert result(life,rows,archives)['budget']['status']!='RECONCILED'


@pytest.mark.asyncio
@pytest.mark.parametrize('missing',[False,True])
async def test_late_entry_without_recorded_time_cannot_fetch_a_budget_parent(monkeypatch,missing):
    from strategies.hrs import acceptance_report as module
    life,rows,_,row=sources();row['recorded_at']=None
    if missing:row.pop('recorded_at')
    async def never(*args,**kwargs):
        raise AssertionError('no verified identity, no parent fetch')
        yield
    monkeypatch.setattr(module,'_bounded_source_rows',never)
    assert await module._read_budget_sources(object(),{'samples':[life]},rows,ACCOUNT,NOW)==[]
