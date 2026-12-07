"""发布证据须重算新代已沉淀证书，并保留真实回撤拒绝。"""
import copy
import importlib.util
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[2]


def load():
    path=ROOT/'deployment/daily-dec7-observation-fix/evidence.py'
    assert path.exists(), 'settled certificate and fresh equity evidence gate missing'
    spec=importlib.util.spec_from_file_location('observation_evidence',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def certificate_fixture():
    profile=dict(boundary_id=5,profile_hash='profile',baseline_digest='baseline',slot='slot')
    proof=dict(source_id='cert',capture_boundary_id=5,profile_hash='profile',baseline_digest='baseline',start_ms=2001,end_ms=3000,cutoff_ms=123000)
    runtime=dict(admissions=[dict(id=1,account_id='default',container_id='old',generation=1,slot_id='slot',admitted_at=1000),dict(id=2,account_id='default',container_id='new',generation=2,slot_id='slot',admitted_at=2000,profile_hash='profile',profile_boundary_id=5)],
        boots=[dict(account_id='default',slot_id='slot',generation=1,boot_id='oldboot',claimed_at=1000),dict(account_id='default',slot_id='slot',generation=2,boot_id='newboot',claimed_at=2000,created_by='trading_user')],
        events=[dict(account_id='default',slot_id='slot',generation=1,kind='source_denied'),dict(account_id='default',slot_id='slot',generation=2,kind='observed')])
    snapshot=dict(observed_at=123000,runtime=runtime,facts=[dict(id=5,account_id='default',kind='capture_boundary',observed_at=500,payload=dict(profile_hash='profile',installation_baseline_digest='baseline')),dict(id=6,account_id='default',kind='protocol_window',payload=proof)])
    return snapshot,profile


def test_recomputes_certificate_with_complete_old_negative_history_and_new_boot():
    m=load();snapshot,profile=certificate_fixture();seen=[]
    def validate(fact,facts,runtime,account):
        seen.append((facts,runtime));return fact['payload']
    proof=m.select_certificate(snapshot,'new',profile,validate)
    assert proof['generation']==2 and proof['boot_id']=='newboot'
    assert seen[0][0] is snapshot['facts'] and seen[0][1] is snapshot['runtime']
    assert seen[0][1]['events'][0]['kind']=='source_denied'


@pytest.mark.parametrize('change',['old_window','unsettled','no_boot','invalid','new_negative'])
def test_old_unsettled_or_unrecomputable_certificate_cannot_satisfy_new_generation(change):
    m=load();snapshot,profile=certificate_fixture()
    if change=='old_window':snapshot['facts'][-1]['payload']['start_ms']=1999
    elif change=='unsettled':snapshot['facts'][-1]['payload']['cutoff_ms']=122999
    elif change=='no_boot':snapshot['runtime']['boots'].pop()
    elif change=='new_negative':snapshot['runtime']['events'].append(dict(account_id='default',slot_id='slot',generation=2,kind='source_denied'))
    result=m.select_certificate(snapshot,'new',profile,lambda fact,*a:None if change=='invalid' else fact['payload'])
    assert result is None


def test_fresh_ready_parent_with_allowed_false_and_rolling_latch_is_correct():
    m=load();payload=dict(account_id='default',as_of=1000,capture=dict(captured_at=1000),result=dict(ready=True,allowed=False,reasons=['rolling_30_day_drawdown_latched']))
    row=dict(account_id='default',checked_at=2000,as_of=1000,valid_until=121000,ready=True,allowed=False,reasons=payload['result']['reasons'],
        evidence_sha256='hash',evidence_as_of=1000,evidence_available_at=1100,payload=payload,policy_revision=7,active_policy_revision=7,
        gate_state=dict(rolling_latched=True,rolling_latch_scope='rolling_30_day'))
    result=m.validate_equity(row,dict(allowed=False,rolling_latched=True,rolling_latch_scope='rolling_30_day'),lambda p:'hash')
    assert result['allowed'] is False and result['ready'] is True and result['rolling_latched'] is True
    for key,value in [('checked_at',121001),('ready',False),('allowed',True),('active_policy_revision',8),('evidence_sha256','wrong')]:
        bad=copy.deepcopy(row);bad[key]=value
        with pytest.raises(RuntimeError):m.validate_equity(bad,dict(allowed=False,rolling_latched=True,rolling_latch_scope='rolling_30_day'),lambda p:'hash')


def test_equity_json_payload_keeps_original_float_encoding_for_parent_hash():
    import json
    from types import SimpleNamespace
    from strategies.hrs.equity_evidence import canonical
    m=load();payload=dict(account_id='default',as_of=1000,capture=dict(captured_at=1000,probe_duration=.1),result=dict(ready=True,allowed=False,reasons=['rolling_30_day_drawdown_latched']))
    row=dict(account_id='default',checked_at=2000,as_of=1000,valid_until=121000,ready=True,allowed=False,reasons=payload['result']['reasons'],
        evidence_sha256=canonical(payload)[1],evidence_as_of=1000,evidence_available_at=1100,payload=json.dumps(payload),policy_revision=7,active_policy_revision=7,
        gate_state=dict(rolling_latched=True,rolling_latch_scope='rolling_30_day'))
    result=m.collect_equity(SimpleNamespace(query_json=lambda sql:row),dict(allowed=False,rolling_latched=True,rolling_latch_scope='rolling_30_day'))
    assert result['allowed'] is False
