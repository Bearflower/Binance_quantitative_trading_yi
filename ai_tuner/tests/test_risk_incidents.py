"""Notification policy must never change financial readiness or hide real breaches."""
from copy import deepcopy
from ai_tuner.monitor.risk_incidents import advance, delivered, transient_failure


def gap(reason='classic_native_watermark_stale'):
    return dict(status='BLOCKED_DATA', reasons=['current_income_attribution_pending'],
                income_attribution=dict(reason=reason, pending=[reason]))


def step(state, summary, stamp, signature='gap'):
    state, event = advance(state, summary, signature, stamp)
    return (delivered(state,event,signature,stamp) if event else state), event


def test_short_failure_and_recovery_are_silent_but_status_stays_blocked():
    summary=gap(); original=deepcopy(summary)
    state,event=step({},summary,0)
    assert event is None and summary==original
    state,event=step(state,dict(status='VERIFIED_WITH_ACCEPTED_HISTORY'),60000)
    assert event is None


def test_persistent_failure_notifies_once_and_recovers_after_stable_fresh_interval():
    state={}
    for at in [0,60000]:
        state,event=step(state,gap(),at); assert event is None
    state,event=step(state,gap(),120000); assert event=='fault'
    state,event=step(state,gap('post_cutoff_fill'),180000,'other'); assert event is None
    for at in range(240000,1140000,60000):
        state,event=step(state,fresh(at),at); assert event is None
    state,event=step(state,fresh(1140000),1140000,'ready'); assert event=='recovery'
    state,event=step(state,fresh(1200000),1200000,'ready'); assert event is None


def test_transient_notices_are_limited_across_flapping_episodes_and_restarts():
    state={}
    for at in [0,60000,120000]: state,event=step(state,gap(),at)
    assert event=='fault'
    for at in range(180000,1080001,60000): state,event=step(state,fresh(at),at)
    assert event=='recovery'
    state=deepcopy(state)  # durable state survives process restart
    for at in [1140000,1200000,1260000]:
        state,event=step(state,gap(),at); assert event is None
    state,event=step(state,gap(),3720000); assert event=='fault'


def test_failed_delivery_does_not_acknowledge_fault_or_recovery():
    state={}
    for at in [0,60000]: state,event=step(state,gap(),at)
    state,event=advance(state,gap(),'gap',120000); assert event=='fault'
    state,event=advance(state,gap(),'gap',180000); assert event=='fault'
    state=delivered(state,event,'gap',180000)
    for at in range(240000,1140000,60000):
        state,event=advance(state,fresh(at),'ready',at); assert event is None
    state,event=advance(state,fresh(1140000),'ready',1140000); assert event=='recovery'
    state,event=advance(state,fresh(1200000),'ready',1200000); assert event=='recovery'


def test_breach_and_unknown_integrity_failure_bypass_delay_and_cooldown():
    state={}
    for at in [0,60000,120000]:state,event=step(state,gap(),at)
    state,event=step(state,dict(status='SAFETY_REVIEW',known_breach={'ratio':'.05'}),121000,'breach')
    assert event=='fault'
    state,event=step(state,dict(status='BLOCKED_DATA',reasons=['account_identity_mismatch']),122000,'identity')
    assert event=='fault'


def test_only_recognised_transport_errors_are_transient():
    assert transient_failure(gap())
    assert transient_failure(gap('post_cutoff_fill'))
    assert not transient_failure(gap('classic_income_owner_conflict'))
    base=dict(status='BLOCKED_DATA',reasons=['classic_risk_collection_failed:BinanceAPIError'])
    assert transient_failure(dict(base,collection_error_code=-1003))
    assert not transient_failure(dict(base,collection_error_code=-2015))
    assert not transient_failure(base)


def test_fast_polls_cannot_fake_elapsed_time_and_flapping_resets_continuity():
    state={}
    for _ in range(4):
        state,event=step(state,gap(),0); assert event is None
    state,event=step(state,dict(status='VERIFIED'),60000)
    state,event=step(state,gap(),120000); assert event is None
    state,event=step(state,gap(),180000); assert event is None
    state,event=step(state,gap(),240000); assert event=='fault'


def test_integrity_escalation_bypasses_even_an_identical_active_fingerprint():
    state={}
    timeout=dict(status='BLOCKED_DATA',reasons=['classic_risk_collection_failed:TimeoutError'])
    for at in [0,60000,120000]:state,event=step(state,timeout,at,'same')
    assert event=='fault'
    integrity=dict(status='BLOCKED_DATA',reasons=['classic_risk_collection_failed:ClassicAttributionBlocked'])
    state,event=step(state,integrity,180000,'same')
    assert event=='fault'
    state,event=step(state,integrity,240000,'same')
    assert event is None


def test_reported_production_flapping_trace_is_silent_without_reclassifying_samples():
    import json
    from pathlib import Path
    rows=json.loads((Path(__file__).parents[2]/'tests/fixtures/risk_alerts_20261203.json').read_text())['rows']
    original=deepcopy(rows);state={};events=[]
    for row in rows:
        summary=row['summary']
        signature=json.dumps(summary,sort_keys=True)
        state,event=step(state,summary,row['at_ms'],signature)
        if event:events.append(event)
    assert events==[]
    assert rows==original
    assert sum(row['summary']['status']=='BLOCKED_DATA' for row in rows)==16


def test_persistent_sampling_gap_with_transient_watermark_is_one_notification_incident():
    from ai_tuner.monitor.risk_incidents import notification_signature
    state={};events=[]
    base=dict(status='BLOCKED_DATA',reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234000)
    mixed=dict(base,reasons=['classic_sampling_gap','current_income_attribution_pending'],
               income_attribution=dict(reason='classic_native_watermark_stale',pending=['classic_native_watermark_stale']))
    original=deepcopy(mixed)
    for i,row in enumerate([mixed,base,mixed,base]):
        state,event=step(state,row,i*60000,notification_signature(row))
        if event:events.append(event)
    assert events==['fault'] and mixed==original
    assert notification_signature(base)!=notification_signature(dict(base,unresolved_sampling_gap_through_ms=2234000))


def test_sampling_gap_normalization_preserves_real_attribution_conflict_and_breach():
    from ai_tuner.monitor.risk_incidents import notification_signature
    base=dict(status='BLOCKED_DATA',reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234000)
    conflict=dict(base,reasons=['classic_sampling_gap','current_income_attribution_pending'],
                  income_attribution=dict(reason='unknown_order_owner',pending=['unknown_order_owner']))
    mixed=dict(base,reasons=['classic_sampling_gap','current_income_attribution_pending'],
               income_attribution=dict(reason='classic_native_watermark_stale',pending=['classic_native_watermark_stale'],rejected=[{'reason':'owner_conflict'}]))
    assert notification_signature(conflict)!=notification_signature(base)
    assert notification_signature(mixed)!=notification_signature(base)
    assert notification_signature(dict(base,status='SAFETY_REVIEW',known_breach={'ratio':'.05'}))!=notification_signature(base)


def test_event_set_preserves_gap_across_timeout_and_restart_without_realert():
    import json
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    base=dict(status='BLOCKED_DATA', account_id='a', reasons=['classic_sampling_gap'],
              unresolved_sampling_gap_through_ms=1234)
    state,events=advance_events({},base,0)
    assert len(events)==1
    state=delivered_event(state,events[0],0)
    timeout=dict(status='BLOCKED_DATA', account_id='a', reasons=['classic_risk_collection_failed:TimeoutError'])
    state,events=advance_events(state,timeout,60000)
    assert events==[]
    state=json.loads(json.dumps(state))
    state,events=advance_events(state,base,120000)
    assert events==[]
    state,events=advance_events(state,dict(base,unresolved_sampling_gap_through_ms=2345),180000)
    assert [e['kind'] for e in events]==['fault']


def test_event_set_independent_conflict_breach_and_delivery_retry():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    base=dict(status='BLOCKED_DATA', reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234)
    state,events=advance_events({},base,0)
    state=delivered_event(state,events[0],0)
    mixed=dict(base,reasons=['classic_sampling_gap','account_identity_mismatch'],known_breach={'ratio':'.07'})
    state,events=advance_events(state,mixed,60000)
    assert {e['issue_type'] for e in events}=={'account_identity_mismatch','known_breach'}
    state,again=advance_events(state,mixed,120000)
    assert {e['incident_id'] for e in again}=={e['incident_id'] for e in events}
    for event in again: state=delivered_event(state,event,120000)
    state,events=advance_events(state,dict(mixed,known_breach={'ratio':'.08'}),180000)
    assert events==[]


def test_event_recovery_requires_fresh_capture_and_resolved_history():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    base=dict(status='BLOCKED_DATA', reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234)
    state,events=advance_events({},base,0);state=delivered_event(state,events[0],0)
    for at in [60000,120000]:
        state,events=advance_events(state,dict(status='VERIFIED',latest_capture_available=False),at)
        assert events==[]
    for at in [180000,240000]:
        state,events=advance_events(state,dict(base,status='VERIFIED'),at)
        assert events==[]
    state,events=advance_events(state,fresh(300000),300000);assert events==[]
    state,events=advance_events(state,fresh(360000),360000)
    assert len(events)==1 and events[0]['kind']=='recovery'
    state,again=advance_events(state,fresh(420000),420000)
    assert again[0]['incident_id']==events[0]['incident_id']
    state=delivered_event(state,again[0],420000)
    state,events=advance_events(state,fresh(480000),480000);assert events==[]


def test_v1_delivered_gap_migrates_without_duplicate_fault():
    from ai_tuner.monitor.risk_incidents import advance_events, notification_signature
    base=dict(status='BLOCKED_DATA', reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234)
    old=dict(version=1, active_alert=True,alert_signature=notification_signature(base),last_delivered_ms=0)
    state,events=advance_events(old,base,60000)
    assert state['version']==2 and events==[]
    assert any(i['fault_delivered'] for i in state['incidents'].values())
    assert old['version']==1


def test_new_account_does_not_recover_another_accounts_incidents():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    state,events=advance_events({},dict(status='BLOCKED_DATA',account_id='a',reasons=['account_identity_mismatch']),0)
    state=delivered_event(state,events[0],0)
    for at in [60000,120000]:
        state,events=advance_events(state,dict(status='VERIFIED',account_id='b'),at)
        assert events==[]


def test_structured_owner_conflict_has_one_identity_despite_reason_and_symbol_changes():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    summary=dict(status='BLOCKED_DATA',reasons=['current_income_attribution_pending'],
        income_attribution=dict(reason='owner_conflict',pending=[dict(reason='owner_conflict',conflict_id='c1',symbol='BTC')]))
    state,events=advance_events({},summary,0)
    assert len(events)==1
    state=delivered_event(state,events[0],0)
    summary['income_attribution']['pending'][0]['symbol']='ETH'
    state,events=advance_events(state,summary,60000)
    assert events==[]
    summary['income_attribution']['pending'][0]['conflict_id']='c2'
    state,events=advance_events(state,summary,120000)
    assert len(events)==1


def test_event_transient_absence_resets_consecutive_failure_window():
    from ai_tuner.monitor.risk_incidents import advance_events
    state={}
    for at in [0,600000,1200000,1800000]:
        state,events=advance_events(state,gap(),at)
        assert events==[]
        state,events=advance_events(state,dict(status='VERIFIED'),at+60000)
        assert events==[]


def test_unknown_owner_conflicts_on_different_symbols_are_independent():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    summary=dict(status='BLOCKED_DATA',reasons=['current_income_attribution_pending'],
        income_attribution=dict(reason='unknown_order_owner',pending=[dict(reason='unknown_order_owner',symbol='BTC')]))
    state,events=advance_events({},summary,0)
    assert len(events)==1
    state=delivered_event(state,events[0],0)
    summary['income_attribution']['pending'][0]['symbol']='ETH'
    state,events=advance_events(state,summary,60000)
    assert len(events)==1 and events[0]['detail']=={'symbol':'ETH'}


def test_native_income_rejection_identity_includes_transaction_type_and_account():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    item=dict(account_id='a',income_type='COMMISSION',tran_id='123',symbol='ETHUSDT',reason='unknown_order_owner')
    summary=dict(account_id='a',status='BLOCKED_DATA',reasons=['current_income_attribution_pending'],
                 income_attribution=dict(pending=[item],rejected=[item]))
    state,events=advance_events({},summary,0)
    assert len(events)==1
    state=delivered_event(state,events[0],0)
    for field,value in [('tran_id','124'),('income_type','REALIZED_PNL'),('account_id','b')]:
        item[field]=value
        state,events=advance_events(state,summary,60000)
        assert len(events)==1,field
        state=delivered_event(state,events[0],60000)


def test_known_attribution_exception_reasons_are_independent_integrity_events():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    summary=dict(status='BLOCKED_DATA',reasons=['classic_risk_collection_failed:ClassicAttributionBlocked'],
                 collection_error_reason='classic_native_coverage_incomplete')
    state,events=advance_events({},summary,0)
    state=delivered_event(state,events[0],0)
    summary['collection_error_reason']='classic_income_owner_conflict'
    state,events=advance_events(state,summary,1)
    assert len(events)==1
    assert events[0]['detail']['collection_error_reason']=='classic_income_owner_conflict'


def test_order_identifiers_are_scoped_to_symbol():
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event
    item=dict(order_id='12',symbol='BTCUSDT',reason='unknown_order_owner')
    summary=dict(status='BLOCKED_DATA',reasons=['current_income_attribution_pending'],
                 income_attribution=dict(pending=[item]))
    state,events=advance_events({},summary,0);state=delivered_event(state,events[0],0)
    item['symbol']='ETHUSDT'
    state,events=advance_events(state,summary,1)
    assert len(events)==1


def test_raw_collection_error_text_is_not_persisted_in_incident_identity():
    from ai_tuner.monitor.risk_incidents import advance_events
    import json
    state,events=advance_events({},dict(status='BLOCKED_DATA',
        reasons=['classic_risk_collection_failed:ClassicAttributionBlocked'],
        collection_error_reason='classic_conflict https://private.example/?token=secret'),0)
    assert len(events)==1
    assert 'private.example' not in json.dumps(state)
    assert 'secret' not in json.dumps(events)


import pytest


def lifecycle_step(state, summary, stamp, version, acknowledge=True):
    from ai_tuner.monitor.risk_incidents import advance_events, delivered_event, notification_signature
    if version == 1:
        signature=notification_signature(summary)
        state,event=advance(state,summary,signature,stamp)
        if event and acknowledge:state=delivered(state,event,signature,stamp)
        return state,([event] if event else [])
    state,events=advance_events(state,summary,stamp)
    if acknowledge:
        for event in events:state=delivered_event(state,event,stamp)
    return state,[event['kind'] for event in events]


def fresh(stamp,account='default'):
    return dict(status='VERIFIED',as_of_ms=stamp,account_id=account,budget_id='budget')


def active_transient(version):
    state={}
    for at in (0,60000,120000):state,events=lifecycle_step(state,gap(),at,version)
    assert events==['fault']
    return state


@pytest.mark.parametrize('version',[1,2])
def test_long_transient_short_recovery_never_reopens_after_cooldown(version):
    state=active_transient(version)
    state,events=lifecycle_step(state,gap(),3720000,version);assert events==[]
    for at in (3780000,3840000):
        state,events=lifecycle_step(state,fresh(at),at,version);assert events==[]
    for at in (3900000,3960000,4020000):
        state,events=lifecycle_step(state,gap(),at,version);assert events==[]


@pytest.mark.parametrize('version',[1,2])
def test_transient_recovery_needs_fifteen_minutes_and_survives_restart(version):
    import json
    state=active_transient(version)
    for at in range(180000,1080000,60000):
        state,events=lifecycle_step(state,fresh(at),at,version);assert events==[]
        state=json.loads(json.dumps(state))
    state,events=lifecycle_step(state,fresh(1080000),1080000,version,False)
    assert events==['recovery']
    state,events=lifecycle_step(state,fresh(1140000),1140000,version)
    assert events==['recovery']  # failed delivery wasn't acknowledged
    state,events=lifecycle_step(state,fresh(1200000),1200000,version)
    assert events==[]


@pytest.mark.parametrize('version',[1,2])
@pytest.mark.parametrize('interruption',['repeat','stale','missing','other_account','unavailable','clock_rollback','gap','missing_account','reason','not_ready','unverified'])
def test_transient_recovery_requires_uninterrupted_fresh_advancing_evidence(version,interruption):
    state=active_transient(version)
    for at in range(180000,1020000,60000):
        state,events=lifecycle_step(state,fresh(at),at,version);assert events==[]
    at=1020000;summary=fresh(at)
    if interruption=='repeat':summary['as_of_ms']=960000
    elif interruption=='stale':summary['as_of_ms']=at-120001
    elif interruption=='missing':summary.pop('as_of_ms')
    elif interruption=='other_account':summary['account_id']='other'
    elif interruption=='unavailable':summary['latest_capture_available']=False
    elif interruption=='clock_rollback':at=900000;summary=fresh(at)
    elif interruption=='gap':at=1080001;summary=fresh(at)
    elif interruption=='missing_account':summary.pop('account_id')
    elif interruption=='reason':summary['income_attribution']={'reason':'classic_native_watermark_stale'}
    elif interruption=='not_ready':summary['income_attribution']={'ready':False}
    elif interruption=='unverified':summary['financial_evidence_verified']=False
    state,events=lifecycle_step(state,summary,at,version);assert events==[]
    for at in (1140000,1200000):
        state,events=lifecycle_step(state,fresh(at),at,version);assert events==[]


@pytest.mark.parametrize('version',[1,2])
def test_safety_event_is_immediate_during_transient_recovery_hold(version):
    state=active_transient(version)
    for at in (180000,240000):state,events=lifecycle_step(state,fresh(at),at,version)
    state,events=lifecycle_step(state,dict(status='SAFETY_REVIEW',known_breach={'ratio':'.08'}),241000,version)
    assert events==['fault']


def test_rejected_attribution_cannot_be_classified_transient():
    summary=gap();summary['income_attribution']['rejected']=[dict(reason='unknown_order_owner',tran_id=42)]
    assert transient_failure(summary) is False


@pytest.mark.parametrize('version',[1,2])
def test_undelivered_transient_fault_never_emits_recovery(version):
    state={}
    for at in (0,60000,120000):state,events=lifecycle_step(state,gap(),at,version,False)
    assert events==['fault']
    for at in range(180000,1200001,60000):
        state,events=lifecycle_step(state,fresh(at),at,version,False)
        # v2 持续补发未确认的原故障，任何版本都不能凭空恢复。
        assert events == ([] if version == 1 else ['fault'])


@pytest.mark.parametrize('version',[1,2])
def test_safety_escalation_preserves_existing_transient_recovery_requirement(version):
    state=active_transient(version)
    state,events=lifecycle_step(state,dict(status='SAFETY_REVIEW',known_breach={'ratio':'.08'}),180000,version)
    assert events==['fault']
    for at in (240000,300000):
        state,events=lifecycle_step(state,fresh(at),at,version)
        assert events==[]


@pytest.mark.parametrize('version',[1,2])
def test_rejected_owner_fault_bypasses_transient_hold(version):
    state=active_transient(version)
    summary=gap();summary['income_attribution']['rejected']=[dict(reason='unknown_order_owner',tran_id=42)]
    state,events=lifecycle_step(state,summary,180000,version)
    assert events==['fault']


def test_legacy_active_transient_keeps_hold_across_immediate_safety_escalation():
    state=dict(version=1,active_alert=True,alert_transient=True,alert_signature='old',last_data_alert_ms=0)
    state,events=lifecycle_step(state,dict(status='SAFETY_REVIEW',known_breach={'ratio':'.08'}),180000,1)
    assert events==['fault']
    for at in (240000,300000):
        state,events=lifecycle_step(state,fresh(at),at,1)
        assert events==[]
