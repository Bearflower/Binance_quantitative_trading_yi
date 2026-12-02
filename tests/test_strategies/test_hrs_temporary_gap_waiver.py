import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from strategies.hrs.decision_capture import canonical_payload
from strategies.hrs.equity_evidence import canonical
from strategies.hrs.loss_gate import LossGateState
from strategies.hrs.risk_ledger import EquityCheckpoint
from strategies.hrs.temporary_gap_waiver import KIND, apply_authorization, validate_authorization

NOW = datetime(2026, 12, 2, 2, tzinfo=timezone.utc)


def fixture():
    refs = []
    for i in range(2):
        receipt = dict(kind='accepted_live_mark_gap_v1', account_id='test', segment_id='segment', sample=i)
        refs.append(dict(receipt_sha256=canonical(receipt)[1], available_at=NOW-timedelta(days=1), receipt=receipt))
    hashes = [r['receipt_sha256'] for r in refs]
    payload = dict(kind=KIND, account_id='test', segment_id='segment', enabled=True,
                   effective_at=NOW.isoformat(), expires_at=(NOW+timedelta(days=7)).isoformat(),
                   approval_ref='user-approval', receipt_sha256=hashes)
    row = dict(payload=payload, payload_sha256=canonical_payload(payload)[1], available_at=NOW)
    gate = LossGateState('segment', NOW.date(), day_origin_nav=Decimal('1'),
                         rolling_latched=True, rolling_latch_scope='inception_segment', as_of=NOW)
    ledger = SimpleNamespace(as_of=NOW, inception=NOW-timedelta(days=1))
    samples = [EquityCheckpoint('segment',NOW-timedelta(minutes=2),Decimal('100'),Decimal('100'),Decimal('1')),
               EquityCheckpoint('segment',NOW,Decimal('99'),Decimal('100'),Decimal('.99'))]
    bounds = [dict(as_of=NOW.isoformat(), low_nav='.8', high_nav='1.1', receipt_sha256=h) for h in hashes]
    args = dict(result=dict(ready=True, allowed=False, reasons=['inception_segment_drawdown_latched']),
                gate=gate, ledger=ledger, samples=samples, source=dict(receipts=refs,bounds=bounds))
    return row, args


def test_authorization_survives_serialization_and_expires_at_exact_boundary():
    import json
    row, _ = fixture()
    row['payload'] = json.dumps(row['payload'])
    assert validate_authorization(row,account='test',segment='segment',now=NOW)
    assert validate_authorization(row,account='test',segment='segment',now=NOW+timedelta(days=7)) is None
    assert validate_authorization(row,account='test',segment='segment',now=NOW-timedelta(seconds=1)) is None


@pytest.mark.parametrize('damage', ['hash','account','segment','duration','receipt','approval'])
def test_invalid_receipt_denies(damage):
    row, _ = fixture()
    if damage == 'hash':
        row['payload_sha256'] = 'bad'
    else:
        key,value = dict(account=('account_id','other'), segment=('segment_id','other'),
                         duration=('expires_at',(NOW+timedelta(days=8)).isoformat()),
                         receipt=('receipt_sha256',['bad','bad']), approval=('approval_ref',''))[damage]
        row['payload'][key] = value
        row['payload_sha256'] = canonical_payload(row['payload'])[1]
    with pytest.raises(ValueError):
        validate_authorization(row,account='test',segment='segment',now=NOW)


def test_approved_bounds_allow_without_altering_original_latch_or_result():
    row,args=fixture()
    original=copy.deepcopy(args)
    result,status=apply_authorization(row['payload'],**args)
    assert status=='active' and result['allowed'] is True
    assert args['gate'].rolling_latched and args['result']==original['result']


@pytest.mark.parametrize('reason',['daily_loss_latched','allocation_month_missing','current_nav_history_incomplete'])
def test_other_denials_remain(reason):
    row,args=fixture()
    args['result']['reasons'].append(reason)
    assert apply_authorization(row['payload'],**args)[0]['allowed'] is False


@pytest.mark.parametrize('risk',['actual','unapproved_bound','daily'])
def test_new_risk_still_denies(risk):
    row,args=fixture()
    if risk=='actual':
        args['samples'][-1]=EquityCheckpoint('segment',NOW,Decimal('90'),Decimal('100'),Decimal('.9'))
    elif risk=='unapproved_bound':
        args['source']['bounds'].append(dict(as_of=NOW.isoformat(),low_nav='.8',high_nav='1',receipt_sha256='new'))
    else:
        from dataclasses import replace
        args['gate']=replace(args['gate'],daily_latched=True)
    assert apply_authorization(row['payload'],**args)[0]['allowed'] is False


def test_changed_approved_source_fails():
    row,args=fixture()
    args['source']['receipts'][0]['receipt']['sample']='changed'
    with pytest.raises(ValueError,match='receipt_invalid'):
        apply_authorization(row['payload'],**args)

@pytest.mark.asyncio
@pytest.mark.parametrize('result', [
    dict(ready=False,allowed=False,reasons=['local_position_inventory_conflict']),
    dict(ready=True,allowed=False,reasons=['daily_loss_latched']),
    dict(ready=True,allowed=True,reasons=[]),
])
async def test_nonwaivable_projection_does_not_read_permit(result):
    from unittest.mock import AsyncMock
    from strategies.hrs.temporary_gap_waiver import apply_temporary_gap_waiver
    connection=SimpleNamespace(fetchrow=AsyncMock(side_effect=AssertionError('不应读取授权')))
    evidence=dict(segment_id=None,as_of=NOW,available_at=NOW)
    projected,expiry=await apply_temporary_gap_waiver(connection,'test',result,evidence,now=NOW)
    assert projected==result and expiry is None
    connection.fetchrow.assert_not_called()
