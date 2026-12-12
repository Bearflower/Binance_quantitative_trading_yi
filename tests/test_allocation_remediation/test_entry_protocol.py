from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID
import copy
import pytest


def test_contract_canonical_database_and_json_parity():
    from strategies.hrs.entry_protocol_contract import digest
    assert digest({'quantity': Decimal('2.00'), 'claimed_at': datetime(2026, 1, 1, tzinfo=timezone.utc), 'slot_id': UUID(int=1)}) == digest({'quantity': 2, 'claimed_at': '2026-01-01T00:00:00+00:00', 'slot_id': str(UUID(int=1))})


def fixture():
    from strategies.hrs.entry_protocol_contract import GUARD_FILES, profile_digest
    p = dict(source_version='hrs_entry_transport_v2', account_id='default', account_mode='portfolio_margin', credential_fingerprint='a'*64,
             guard_files={k:'b'*64 for k in GUARD_FILES}, reviewed_by='reviewer', release_sha='c'*40,
             installation_baseline_digest='d'*64, host_boot_id=str(UUID(int=1)), daemon_epoch='e'*64)
    p['profile_hash'] = profile_digest(p)
    facts=[dict(id=1,account_id='default',kind='capture_boundary',created_by='postgres',observed_at='2026-01-01T00:00:00Z',payload=p)]
    runtime=dict(audit_healthy=True,admissions=[dict(id=1, account_id='default',slot_id=str(UUID(int=2)),generation=1,container_id='f'*64,profile_boundary_id=1,profile_hash=p['profile_hash'],credential_fingerprint='a'*64,producer_started_at='2026-01-01T00:00:00Z',admitted_at='2026-01-01T00:00:00Z',runtime_metadata={},created_by='entry_protocol_reviewer')],
                 boots=[dict(account_id='default',slot_id=str(UUID(int=2)),generation=1,boot_id=str(UUID(int=3)),credential_fingerprint='a'*64,claimed_at='2026-01-01T00:00:00Z',created_by='trading_user')],events=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='observed',event_time='2026-01-01T00:00:02Z',observed_at='2026-01-01T00:00:02Z',event_key='a'*64,payload={},created_by='entry_protocol_reviewer')],transports=[])
    return facts,runtime


def deleted_certificate_fixture(deleted=True):
    """两边界场景：旧 admission 无 stopped，当前边界可选声明已删除前驱。"""
    from strategies.hrs.entry_protocol_contract import profile_digest
    facts,runtime=fixture()
    facts[0]['observed_at']='2025-12-30T00:00:00Z'
    old='0'*64;runtime['admissions'][0]['container_id']=old
    current=dict(facts[0]['payload'],host_boot_id=str(UUID(int=9)))
    if deleted:current['deleted_predecessors']=[old]
    current['profile_hash']=profile_digest(current)
    facts.append(dict(id=5,account_id='default',kind='capture_boundary',created_by='postgres',
        observed_at='2025-12-31T00:00:00Z',payload=current))
    runtime['admissions'].append(dict(runtime['admissions'][0],id=2,generation=2,container_id='9'*64,
        profile_boundary_id=5,profile_hash=current['profile_hash']))
    runtime['boots'].append(dict(runtime['boots'][0],generation=2,boot_id=str(UUID(int=4))))
    runtime['events']=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='observed',
        event_time='2026-01-01T00:00:02Z',observed_at='2026-01-01T00:00:02Z',event_key='a'*64,
        payload={},created_by='entry_protocol_reviewer'),
        dict(id=2,account_id='default',slot_id=str(UUID(int=2)),generation=2,kind='observed',
        event_time='2026-01-01T00:00:03Z',observed_at='2026-01-01T00:00:03Z',event_key='b'*64,
        payload={},created_by='entry_protocol_reviewer')]
    return facts,runtime


def certificate():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=fixture()
    start=1767225600001
    p=build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=start,end_ms=start+1000,cutoff_ms=start+121000)
    return facts,runtime,dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=p)


def test_empty_scope_requires_verified_contract():
    from ai_tuner.allocation.entry_protocol import validate_certificate
    facts,runtime,fact=certificate()
    assert validate_certificate(fact,facts,runtime,'default')['symbols']==[]
    runtime['boots']=[]
    assert validate_certificate(fact,facts,runtime,'default') is None


@pytest.mark.parametrize('change', ['creator','profile','future','source','late_gap','duplicate'])
def test_certificate_rejects_tamper_and_late_gaps(change):
    from ai_tuner.allocation.entry_protocol import validate_certificate
    facts,runtime,fact=certificate()
    if change=='creator': fact['created_by']='trading_user'
    if change=='profile': facts[0]['payload']['guard_files'].pop(next(iter(facts[0]['payload']['guard_files'])))
    if change=='future': fact['observed_at']='2026-01-01T00:00:01Z'
    if change=='source': fact['payload']['source_id']='fake'
    if change=='duplicate': runtime['boots'].append(copy.deepcopy(runtime['boots'][0]))
    if change=='late_gap': runtime['events'].append(dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='continuity_gap',event_time='2026-01-01T00:00:00Z',observed_at='2026-01-02T00:00:00Z',event_key='b'*64,payload={},created_by='entry_protocol_reviewer'))
    assert validate_certificate(fact,facts,runtime,'default') is None


def test_activity_accepts_valid_empty_v2_but_rejects_invalid_boot():
    from ai_tuner.allocation.activity_evidence import project_activity_evidence
    facts,runtime,fact=certificate()
    batch=dict(id=3,account_id='default',kind='collection_batch',payload=dict(source='signed_pm_get_order_v1',finished_ms=fact['payload']['cutoff_ms'],candidate_sha256='a'*64,candidate_count=0,credential_fingerprint='b'*64))
    p=fact['payload']
    result=project_activity_evidence([],[],[],[],facts+[fact,batch],'default',p['start_ms'],p['end_ms'],['hrs'],runtime_evidence=runtime)['hrs']
    assert result['coverage_complete'] is True
    assert result['owned_entry_fills']==0
    runtime['boots']=[]
    result=project_activity_evidence([],[],[],[],facts+[fact,batch],'default',p['start_ms'],p['end_ms'],['hrs'],runtime_evidence=runtime)['hrs']
    assert result['coverage_complete'] is False


def test_stale_runtime_admission_cannot_certify_future_zero():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=fixture()
    runtime['events']=[]
    with pytest.raises(ValueError, match='observation'):
        build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)


def test_timestamp_precision_and_json_decimal_parity():
    from strategies.hrs.entry_protocol_contract import digest
    assert digest({'event_time':datetime(2026,1,1,0,0,0,100000,tzinfo=timezone.utc)})==digest({'event_time':'2026-01-01T00:00:00.1Z'})
    assert digest({'payload':'{"quantity":0.1234567890123456789}'})==digest({'payload':{'quantity':Decimal('0.1234567890123456789')}})


@pytest.mark.parametrize('order_type', ['MARKET', 'LIMIT'])
def test_transport_receipt_binds_committed_submitting_state_without_counting_execution(order_type):
    from ai_tuner.allocation.entry_protocol import build_certificate, validate_certificate
    facts,runtime=fixture()
    intent=dict(account_id='default',strategy_id='hrs',client_order_id='entry',symbol='AAAUSDT',quantity=Decimal('2'),state='reserved',price=Decimal('123.40'),geometry={'entry_side':'BUY','entry_price':'123.40','entry_protocol_slot':str(UUID(int=2)),'entry_protocol_version':'hrs_entry_transport_v2'},created_at='2026-01-01T00:00:00Z')
    facts.append(dict(id=2,account_id='default',kind='intent',created_by='postgres',observed_at='2026-01-01T00:00:00Z',payload=intent))
    facts.append(dict(id=3,account_id='default',kind='intent_state',created_by='postgres',observed_at='2026-01-01T00:00:00.1Z',payload=dict(intent,state='submitting')))
    runtime['transports']=[dict(receipt_id=str(UUID(int=4)),account_id='default',client_order_id='entry',intent_fact_id=3,slot_id=str(UUID(int=2)),generation=1,boot_id=str(UUID(int=3)),profile_hash=facts[0]['payload']['profile_hash'],symbol='AAAUSDT',side='BUY',quantity=2,order_type=order_type,limit_price=Decimal('123.4') if order_type=='LIMIT' else None,admitted_at='2026-01-01T00:00:00.2Z',created_by='trading_user')]
    p=build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)
    assert p['transport_count']==1 and p['intent_count']==1
    fact=dict(id=4,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=p)
    assert validate_certificate(fact,facts,runtime,'default') is not None
    runtime['transports'][0]['quantity']=3
    assert validate_certificate(fact,facts,runtime,'default') is None


def test_retained_stopped_predecessor_can_be_rearmed_before_interval():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=fixture()
    runtime['events']=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='stopped',event_time='2026-01-01T00:00:00Z',observed_at='2026-01-01T00:00:00Z',event_key='b'*64,payload={'restart_disabled':True},created_by='entry_protocol_reviewer')]
    runtime['admissions'].append(dict(runtime['admissions'][0],id=2,generation=2))
    runtime['boots'].append(dict(runtime['boots'][0],generation=2,boot_id=str(UUID(int=4))))
    runtime['events'].append(dict(runtime['events'][0],id=2,generation=2,kind='observed',event_time='2026-01-01T00:00:02Z',observed_at='2026-01-01T00:00:02Z',event_key='c'*64,payload={}))
    assert build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)['intent_count']==0


def test_entire_old_intent_prefix_and_legacy_carryins_are_bound():
    from ai_tuner.allocation.entry_protocol import build_certificate, validate_certificate
    facts,runtime,fact=certificate()
    old=dict(id=3,account_id='default',kind='legacy_intent',created_by='postgres',observed_at='2025-12-31T00:00:00Z',payload=dict(account_id='default',strategy_id='hrs',client_order_id='carry',symbol='OLDUSDT',quantity='2',created_at='2025-12-01T00:00:00Z'))
    facts.append(old)
    assert validate_certificate(fact,facts,runtime,'default') is None
    p=fact['payload']
    new=build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=p['start_ms'],end_ms=p['end_ms'],cutoff_ms=p['cutoff_ms'])
    assert new['symbols']==['OLDUSDT'] and new['intent_count']==1
    from ai_tuner.allocation.activity_evidence import project_activity_evidence
    fact['payload']=new
    report=project_activity_evidence([],[],[],[],facts+[fact],'default',p['start_ms'],p['end_ms'],['hrs'],runtime_evidence=runtime)['hrs']
    assert report['coverage_complete'] is False
    assert 'order_observation_missing' in report['reasons']


@pytest.mark.parametrize('version',[None,'hrs_entry_protocol_v1'])
def test_v2_cannot_downgrade_into_legacy_trust(version):
    from ai_tuner.allocation.activity_evidence import _approved_protocols
    facts,runtime,fact=certificate()
    if version is None:
        fact['payload'].pop('version')
    else:
        fact['payload']['version']=version
    assert _approved_protocols(facts+[fact],'default',runtime)==[]


def test_failed_runtime_immutability_audit_blocks_certificate():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=fixture()
    runtime['audit_healthy']=False
    with pytest.raises(ValueError,match='audit'):
        build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)


@pytest.mark.asyncio
@pytest.mark.parametrize('audit_result', [[],[{'healthy':False}],[{'healthy':None}]])
async def test_reader_runs_separate_runtime_catalog_audit_and_blocks_failed_proof(audit_result):
    from ai_tuner.allocation.activity_evidence import read_activity_evidence, _RUNTIME_AUDIT, _WINDOW_FACTS
    facts,runtime,fact=certificate()
    p=fact['payload']
    batch=dict(id=3,account_id='default',kind='collection_batch',payload=dict(source='signed_pm_get_order_v1',finished_ms=p['cutoff_ms'],candidate_sha256='a'*64,candidate_count=0,credential_fingerprint='b'*64))
    class DB:
        calls=[]
        async def fetch_all(self,query,*args):
            self.calls.append(query)
            if query==_WINDOW_FACTS:return facts+[fact,batch]
            if query==_RUNTIME_AUDIT:return audit_result
            if 'SELECT count(*)=7 AS healthy' in query:return [{'healthy':True}]
            for key,table in [('admissions','runtime_admission'),('boots','boot_claim'),('events','runtime_event'),('transports','transport_receipt')]:
                if 'FROM trading.entry_protocol_'+table in query:return runtime[key]
            return []
    db=DB()
    report=(await read_activity_evidence(db,'default',p['start_ms'],p['end_ms'],['hrs']))['hrs']
    assert _RUNTIME_AUDIT in db.calls
    assert report['coverage_complete'] is False
    assert 'missing_protocol_cutover' in report['reasons']
    assert 'count(t.oid)=12' in _RUNTIME_AUDIT
    assert "pg_get_userbyid(p.proowner)='trading_migration_admin'" in _RUNTIME_AUDIT
    assert "t.tgenabled='A'" in _RUNTIME_AUDIT and 'NOT p.prosecdef' in _RUNTIME_AUDIT


def test_runtime_catalog_contract_is_shared_without_ai_tuner_import():
    from strategies.hrs.entry_protocol_contract import RUNTIME_AUDIT_SQL
    from ai_tuner.allocation.activity_evidence import _RUNTIME_AUDIT
    assert RUNTIME_AUDIT_SQL == _RUNTIME_AUDIT
    assert 'count(t.oid)=12' in RUNTIME_AUDIT_SQL


def test_reviewer_cannot_downgrade_certificate_to_marker_free_legacy_proof():
    from ai_tuner.allocation.activity_evidence import _approved_protocols
    facts,runtime,fact=certificate()
    p=fact['payload']
    fact['payload']={key:p[key] for key in ('capture_boundary_id','start_ms','end_ms','strategy_ids','reviewed_by','source_id','all_entry_paths_before_submit','symbol_universe_complete')}
    fact['payload']['source_id']='legacy-forged'
    fact['payload']['symbols']=['AAAUSDT']
    assert _approved_protocols(facts+[fact],'default',runtime)==[]
    fact['created_by']='postgres'
    assert len(_approved_protocols(facts+[fact],'default',runtime))==1


def upgrade_fixture():
    from strategies.hrs.entry_protocol_contract import profile_digest
    facts,runtime=fixture()
    new=copy.deepcopy(facts[0]);new.update(id=2,observed_at='2026-01-01T00:00:02Z')
    new['payload']['release_sha']='f'*40
    new['payload']['guard_files'][next(iter(new['payload']['guard_files']))]='c'*64
    new['payload']['profile_hash']=profile_digest(new['payload'])
    facts.append(new)
    runtime['events']=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='stopped',event_time='2026-01-01T00:00:01Z',observed_at='2026-01-01T00:00:01Z',event_key='b'*64,payload={'restart_disabled':True},created_by='entry_protocol_reviewer')]
    runtime['admissions'].append(dict(runtime['admissions'][0],id=2,generation=2,profile_boundary_id=2,profile_hash=new['payload']['profile_hash'],producer_started_at='2026-01-01T00:00:02Z',admitted_at='2026-01-01T00:00:02Z'))
    runtime['boots'].append(dict(runtime['boots'][0],generation=2,boot_id=str(UUID(int=4)),claimed_at='2026-01-01T00:00:02Z'))
    runtime['events'].append(dict(runtime['events'][0],id=2,generation=2,kind='observed',event_time='2026-01-01T00:00:05Z',observed_at='2026-01-01T00:00:05Z',event_key='c'*64,payload={}))
    return facts,runtime


def test_new_reviewed_profile_can_follow_proven_stopped_old_profile():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=upgrade_fixture()
    p=build_certificate(facts,runtime,account_id='default',boundary_id=2,start_ms=1767225603000,end_ms=1767225604000,cutoff_ms=1767225725000)
    assert p['profile_hash']==facts[1]['payload']['profile_hash']
    assert p['intent_count']==0


@pytest.mark.parametrize('bad',['missing_stop','restart_enabled','late_stop','bad_old_profile','old_active_observed'])
def test_profile_rollover_never_adopts_old_unretired_runtime(bad):
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=upgrade_fixture()
    if bad=='missing_stop':runtime['events'].pop(0)
    if bad=='restart_enabled':runtime['events'][0]['payload']['restart_disabled']=False
    if bad=='late_stop':runtime['events'][0].update(event_time='2026-01-01T00:00:03Z',observed_at='2026-01-01T00:00:03Z')
    if bad=='bad_old_profile':facts[0]['payload']['release_sha']='bad'
    if bad=='old_active_observed':runtime['events'][0].update(kind='observed',event_time='2026-01-01T00:00:05Z',observed_at='2026-01-01T00:00:05Z')
    with pytest.raises(ValueError):build_certificate(facts,runtime,account_id='default',boundary_id=2,start_ms=1767225603000,end_ms=1767225604000,cutoff_ms=1767225725000)


def test_old_profile_observed_alive_after_recorded_retirement_is_rejected():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=upgrade_fixture()
    runtime['events'].append(dict(runtime['events'][1],id=3,generation=1,event_key='d'*64))
    with pytest.raises(ValueError):build_certificate(facts,runtime,account_id='default',boundary_id=2,start_ms=1767225603000,end_ms=1767225604000,cutoff_ms=1767225725000)


def test_future_admission_outside_negative_does_not_invalidate_prior_certificate():
    from ai_tuner.allocation.entry_protocol import validate_certificate
    facts,runtime,fact=certificate()
    runtime['admissions'].append(dict(runtime['admissions'][0],id=2,generation=2,admitted_at='2026-01-02T00:00:00Z',producer_started_at='2026-01-02T00:00:00Z'))
    runtime['boots'].append(dict(runtime['boots'][0],generation=2,boot_id=str(UUID(int=4)),claimed_at='2026-01-02T00:00:00Z'))
    runtime['events'].append(dict(id=2,account_id='default',slot_id=str(UUID(int=2)),generation=2,kind='continuity_gap',event_time='2026-01-02T00:01:00Z',observed_at='2026-01-02T00:01:00Z',event_key='b'*64,payload={'start_ms':1767312000000,'end_ms':1767312060000},created_by='entry_protocol_reviewer'))
    assert validate_certificate(fact,facts,runtime,'default') is not None
    runtime['events'][-1]['payload']['start_ms']=fact['payload']['start_ms']
    assert validate_certificate(fact,facts,runtime,'default') is None


@pytest.mark.parametrize('bad',[{'start_ms':'not-time','end_ms':1767312060000},{'start_ms':1767312060001,'end_ms':1767312060000}])
def test_malformed_future_negative_cannot_claim_proven_outside_interval(bad):
    from ai_tuner.allocation.entry_protocol import validate_certificate
    facts,runtime,fact=certificate()
    runtime['events'].append(dict(id=2,account_id='default',slot_id=str(UUID(int=2)),generation=2,kind='continuity_gap',event_time='2026-01-02T00:01:00Z',observed_at='2026-01-02T00:01:00Z',event_key='b'*64,payload=bad,created_by='entry_protocol_reviewer'))
    assert validate_certificate(fact,facts,runtime,'default') is None


def test_late_learned_stop_overlapping_old_certificate_remains_authoritative():
    from ai_tuner.allocation.entry_protocol import validate_certificate
    facts,runtime,fact=certificate()
    runtime['events'].append(dict(id=2,account_id='default',slot_id=str(UUID(int=2)),generation=2,kind='stopped',event_time='2026-01-01T00:00:00.5Z',observed_at='2026-01-02T00:01:00Z',event_key='b'*64,payload={'restart_disabled':True},created_by='entry_protocol_reviewer'))
    assert validate_certificate(fact,facts,runtime,'default') is None


@pytest.mark.parametrize('mode',[None,'invalid'])
def test_certificate_requires_explicit_verified_profile_account_mode(mode):
    from ai_tuner.allocation.entry_protocol import build_certificate
    from strategies.hrs.entry_protocol_contract import profile_digest
    facts,runtime=fixture()
    if mode is None:facts[0]['payload'].pop('account_mode',None)
    else:facts[0]['payload']['account_mode']=mode
    facts[0]['payload']['profile_hash']=profile_digest(facts[0]['payload'])
    runtime['admissions'][0]['profile_hash']=facts[0]['payload']['profile_hash']
    with pytest.raises(ValueError,match='profile'):
        build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)


def test_certificate_does_not_normalize_unrelated_fact_payloads_but_checks_all_identities(monkeypatch):
    import ai_tuner.allocation.entry_protocol as helper
    facts,runtime,fact=certificate()
    original=helper.normalize;unrelated_calls=[]
    def counted(value):
        if isinstance(value,dict) and value.get('kind') not in ('capture_boundary','intent','legacy_intent','intent_state'):
            if value.get('kind') in ('flat_position','protocol_window','collection_batch'):
                unrelated_calls.append(value['kind'])
        return original(value)
    monkeypatch.setattr(helper,'normalize',counted)
    unrelated=[dict(id=i,account_id='default',kind='flat_position',payload={'symbol':'OLDUSDT','at_ms':i,'raw_payload':{'unused':'x'*1000}}) for i in range(100,2100)]
    payload=helper.build_certificate(facts+unrelated,runtime,account_id='default',boundary_id=1,start_ms=fact['payload']['start_ms'],end_ms=fact['payload']['end_ms'],cutoff_ms=fact['payload']['cutoff_ms'])
    assert payload==fact['payload']
    assert unrelated_calls==[]
    unrelated[-1]['id']=unrelated[0]['id']
    with pytest.raises(ValueError,match='duplicate source identity'):
        helper.build_certificate(facts+unrelated,runtime,account_id='default',boundary_id=1,start_ms=payload['start_ms'],end_ms=payload['end_ms'],cutoff_ms=payload['cutoff_ms'])


def test_approved_protocol_selection_skips_only_irrelevant_well_formed_windows(monkeypatch):
    import ai_tuner.allocation.activity_evidence as reader
    facts,runtime,fact=certificate();base=fact['payload']['start_ms']
    overlap=copy.deepcopy(fact);overlap['id']=2
    carry=copy.deepcopy(fact);carry['id']=3;carry['payload'].update(start_ms=base-200,end_ms=base-100)
    later=copy.deepcopy(fact);later['id']=4;later['payload'].update(start_ms=base+10000,end_ms=base+11000)
    malformed=copy.deepcopy(fact);malformed['id']=5;malformed['payload']['start_ms']='invalid'
    visited=[]
    def validate(candidate,*args):
        visited.append(candidate['id'])
        return None if candidate['id']==5 else candidate['payload']
    monkeypatch.setattr(reader,'validate_certificate',validate)
    selected=reader._approved_protocols(facts+[overlap,carry,later,malformed],'default',runtime,start_ms=base,end_ms=base+1000,required_created_ms=[base-150])
    assert visited==[2,3,5]
    assert selected==[overlap['payload'],carry['payload']]


@pytest.mark.parametrize('late_gap',[False,True])
def test_old_creation_certificate_is_retained_for_released_carryin_never_submitted_proof(monkeypatch,late_gap):
    import ai_tuner.allocation.activity_evidence as reader
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=fixture();base=1767225600000
    stamp=lambda ms:datetime.fromtimestamp(ms/1000,timezone.utc)
    reservation=dict(account_id='default',strategy_id='hrs',client_order_id='never-sent',symbol='AAAUSDT',quantity='3',revision=7,state='released',created_at=stamp(base+100))
    facts.extend([dict(id=2,account_id='default',kind='intent',created_by='postgres',observed_at=stamp(base+120),payload=dict(reservation,state='reserved')),dict(id=3,account_id='default',kind='intent_state',created_by='postgres',observed_at=stamp(base+700),payload=dict(reservation))])
    runtime['events'].append(dict(runtime['events'][0],id=2,event_time=stamp(base+5000),observed_at=stamp(base+5000),event_key='b'*64))
    for identity,left,right in ((4,base+1,base+1000),(5,base+2000,base+3000)):
        payload=build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=left,end_ms=right,cutoff_ms=right+120000)
        facts.append(dict(id=identity,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at=stamp(base+180000),payload=payload))
    if late_gap:
        runtime['events'].append(dict(runtime['events'][0],id=3,kind='continuity_gap',event_time=stamp(base+500),observed_at=stamp(base+500000),event_key='c'*64,payload={'start_ms':base+1,'end_ms':base+1000}))
    facts.append(dict(id=6,account_id='default',kind='collection_batch',payload=dict(source=reader.SOURCE,finished_ms=base+180000,candidate_count=0,candidate_sha256='a'*64,credential_fingerprint='a'*64)))
    observation=dict(account_id='default',client_order_id='never-sent',symbol='AAAUSDT',outcome='order_not_found',source=reader.SOURCE,order_id=None,raw_payload={},payload_sha256=reader._digest({}),credential_fingerprint='a'*64,observed_at=stamp(base+800))
    seen=[];original=reader.validate_certificate
    def traced(fact,*args):
        seen.append(fact['id']);return original(fact,*args)
    monkeypatch.setattr(reader,'validate_certificate',traced)
    row=reader.project_activity_evidence([reservation],[observation],[],[],facts,'default',base+2000,base+3000,['hrs'],runtime_evidence=runtime)['hrs']
    assert seen==[4,5]
    assert row['coverage_complete'] is (not late_gap)
    assert row['owned_entry_fills']==(None if late_gap else 0)
    assert row['verified_unsubmitted_symbols']==([] if late_gap else ['AAAUSDT'])
    # Oracle: validating all certificates produces the exact same public result.
    scoped=reader._approved_protocols
    monkeypatch.setattr(reader,'_approved_protocols',lambda facts,account,runtime,**kwargs:scoped(facts,account,runtime))
    oracle=reader.project_activity_evidence([reservation],[observation],[],[],facts,'default',base+2000,base+3000,['hrs'],runtime_evidence=runtime)['hrs']
    assert row==oracle


def terminal_stop_fixture():
    facts,runtime=fixture()
    a=runtime['admissions'][0];profile=facts[0]['payload']
    metadata=dict(container_id=a['container_id'],account_id=a['account_id'],slot_id=a['slot_id'],
        started_at=a['producer_started_at'],host_boot_id=profile['host_boot_id'],
        daemon_epoch=profile['daemon_epoch'],credential_fingerprint=a['credential_fingerprint'])
    a['runtime_metadata']=copy.deepcopy(metadata)
    stopped=dict(metadata,running=False,restart_disabled=True,finished_at='2026-01-01T00:00:01Z')
    event=dict(id=1,account_id='default',slot_id=a['slot_id'],generation=1,kind='stopped',
        event_time=stopped['finished_at'],observed_at='2026-01-01T00:00:01Z',event_key='b'*64,
        payload=dict(container_id=a['container_id'],restart_disabled=True,runtime_metadata=stopped),created_by='entry_protocol_reviewer')
    runtime['events']=[event]
    current=dict(a,id=2,generation=2,container_id='e'*64,producer_started_at='2026-01-01T00:00:02Z',admitted_at='2026-01-01T00:00:02Z')
    runtime['admissions'].append(current)
    runtime['boots'].append(dict(runtime['boots'][0],generation=2,boot_id=str(UUID(int=4)),claimed_at=current['admitted_at']))
    runtime['events'].append(dict(event,id=2,generation=2,kind='observed',event_time='2026-01-01T00:00:05Z',observed_at='2026-01-01T00:00:05Z',event_key='c'*64,payload={}))
    return facts,runtime


def build_after_stop(facts,runtime):
    from ai_tuner.allocation.entry_protocol import build_certificate
    return build_certificate(facts,runtime,account_id='default',boundary_id=1,
        start_ms=1767225603000,end_ms=1767225604000,cutoff_ms=1767225725000)


def test_future_generation_certificate_bounds_late_missing_to_proven_terminal_stop():
    facts,runtime=terminal_stop_fixture()
    event=runtime['events'][0]
    runtime['events'].append(dict(event,id=3,kind='missing',event_time='2026-01-02T00:00:00Z',
        observed_at='2026-01-02T00:00:00Z',event_key='d'*64,payload=dict(start_ms=1767225600000,end_ms=1767312000000)))
    assert build_after_stop(facts,runtime)['intent_count']==0


@pytest.mark.parametrize('bad',['creator','container','restart','running','finish','start','host','epoch','credential','late_proof','partial'])
def test_forged_or_uncommitted_terminal_stop_cannot_clip_negative_history(bad):
    facts,runtime=terminal_stop_fixture();stop=runtime['events'][0];meta=stop['payload']['runtime_metadata']
    if bad=='creator':stop['created_by']='trading_user'
    elif bad=='container':meta['container_id']='a'*64
    elif bad=='restart':meta['restart_disabled']=False
    elif bad=='running':meta['running']=True
    elif bad=='finish':meta['finished_at']='2026-01-01T00:00:02Z'
    elif bad=='start':meta['started_at']='2026-01-01T00:00:01Z'
    elif bad=='host':meta['host_boot_id']=str(UUID(int=88))
    elif bad=='epoch':meta['daemon_epoch']='a'*64
    elif bad=='credential':meta['credential_fingerprint']='f'*64
    elif bad=='late_proof':stop['observed_at']='2026-01-02T00:00:00Z'
    elif bad=='partial':stop['payload'].pop('runtime_metadata')
    runtime['events'].append(dict(stop,id=3,kind='missing',created_by='entry_protocol_reviewer',event_time='2026-01-02T00:00:00Z',
        observed_at='2026-01-02T00:00:00Z',event_key='d'*64,payload=dict(start_ms=1767225600000,end_ms=1767312000000)))
    with pytest.raises(ValueError):build_after_stop(facts,runtime)


def test_deleted_predecessor_without_stop_event_certifies_only_when_boundary_lists_it():
    """当前边界 payload 显式列出已删除前驱 container_id 时，无 stopped 事件也可出证。"""
    from ai_tuner.allocation.entry_protocol import build_certificate
    from strategies.hrs.entry_protocol_contract import profile_digest
    facts,runtime=deleted_certificate_fixture()
    horizon=dict(start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)
    assert build_certificate(facts,runtime,account_id='default',boundary_id=5,**horizon)['symbols']==[]
    facts[1]['payload'].pop('deleted_predecessors')
    facts[1]['payload']['profile_hash']=profile_digest(facts[1]['payload'])
    with pytest.raises(ValueError,match='not retired'):
        build_certificate(facts,runtime,account_id='default',boundary_id=5,**horizon)


def test_late_negative_before_stop_remains_authoritative_for_overlapping_old_window():
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=terminal_stop_fixture()
    runtime['admissions']=runtime['admissions'][:1];runtime['boots']=runtime['boots'][:1]
    runtime['events']=runtime['events'][:1]
    stop=runtime['events'][0]
    runtime['events'].append(dict(stop,id=3,kind='continuity_gap',event_time='2026-01-02T00:00:00Z',
        observed_at='2026-01-02T00:00:00Z',event_key='d'*64,payload=dict(start_ms=1767225600000,end_ms=1767312000000)))
    with pytest.raises(ValueError,match='continuity lost'):
        build_certificate(facts,runtime,account_id='default',boundary_id=1,
            start_ms=1767225600100,end_ms=1767225600900,cutoff_ms=1767225725000)


@pytest.mark.parametrize('kind',['observed','continuity_gap','missing','source_denied'])
@pytest.mark.parametrize('learned_later',[False,True])
def test_contrary_live_evidence_after_stop_prevents_clipping_even_when_learned_after_cutoff(kind,learned_later):
    facts,runtime=terminal_stop_fixture();stop=runtime['events'][0]
    admission=runtime['admissions'][0]
    observed='2026-01-02T00:00:00Z' if learned_later else '2026-01-01T00:00:06Z'
    actual=dict(admission['runtime_metadata'],running=True,restart_disabled=False)
    runtime['events'].append(dict(stop,id=3,kind=kind,event_time='2026-01-01T00:00:02Z',observed_at=observed,
        event_key='e'*64,payload=dict(container_id=admission['container_id'],runtime_metadata=actual,
                                     start_ms=1767225601500,end_ms=1767225602000)))
    runtime['events'].append(dict(stop,id=4,kind='missing',event_time='2026-01-02T00:00:00Z',
        observed_at='2026-01-02T00:00:00Z',event_key='d'*64,payload=dict(start_ms=1767225600000,end_ms=1767312000000)))
    with pytest.raises(ValueError,match='continuity lost'):
        build_after_stop(facts,runtime)


def test_terminal_stop_supports_raw_postgres_uuid_events_before_prefix_normalization():
    facts,runtime=terminal_stop_fixture();stop=runtime['events'][0]
    runtime['events'].append(dict(stop,id=3,kind='missing',event_time='2026-01-02T00:00:00Z',
        observed_at='2026-01-02T00:00:00Z',event_key='d'*64,payload=dict(start_ms=1767225600000,end_ms=1767312000000)))
    for event in runtime['events']:event['slot_id']=UUID(event['slot_id'])
    assert build_after_stop(facts,runtime)['intent_count']==0


@pytest.mark.parametrize('kind',['observed','continuity_gap','missing','source_denied'])
@pytest.mark.parametrize('learned_later',[False,True])
@pytest.mark.parametrize('strong_metadata',[False,True])
def test_only_live_after_stop_is_rejected_without_an_additional_overlapping_gap(kind,learned_later,strong_metadata):
    facts,runtime=terminal_stop_fixture();stop=runtime['events'][0];admission=runtime['admissions'][0]
    if not strong_metadata:stop['payload'].pop('runtime_metadata')
    observed='2026-01-02T00:00:00Z' if learned_later else '2026-01-01T00:00:06Z'
    # The negative interval itself is entirely before this certificate. Its
    # live descriptor still disproves the prior terminal-stop declaration.
    at='2026-01-01T00:00:03.5Z' if kind=='observed' else '2026-01-01T00:00:02Z'
    runtime['events'].append(dict(stop,id=3,kind=kind,event_time=at,observed_at=observed,event_key='e'*64,
        payload=dict(container_id=admission['container_id'],
            runtime_metadata=dict(admission['runtime_metadata'],running=True,restart_disabled=False),
            start_ms=1767225601500,end_ms=1767225602000)))
    assert len(runtime['events'])==3
    with pytest.raises(ValueError):build_after_stop(facts,runtime)


def test_deleted_predecessor_evidence_accepts_old_admission_without_stopped():
    """旧 admission 无 stopped 事件，但 boundary.payload.deleted_predecessors 含旧 container_id → build 成功。"""
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=deleted_certificate_fixture()
    p=build_certificate(facts,runtime,account_id='default',boundary_id=5,
                        start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)
    assert p is not None


def test_missing_deleted_predecessor_still_rejects():
    """旧 admission 无 stopped 且无 deleted_predecessors 声明 → 保持 ValueError。"""
    from ai_tuner.allocation.entry_protocol import build_certificate
    facts,runtime=deleted_certificate_fixture(deleted=False)
    with pytest.raises(ValueError, match='old runtime not retired'):
        build_certificate(facts,runtime,account_id='default',boundary_id=5,
                          start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225721001)
