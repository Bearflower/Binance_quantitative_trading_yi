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


def test_persistent_failure_notifies_once_and_recovers_after_two_healthy_samples():
    state={}
    for at in [0,60000]:
        state,event=step(state,gap(),at); assert event is None
    state,event=step(state,gap(),120000); assert event=='fault'
    state,event=step(state,gap('post_cutoff_fill'),180000,'other'); assert event is None
    state,event=step(state,dict(status='VERIFIED'),240000); assert event is None
    state,event=step(state,dict(status='VERIFIED'),300000,'ready'); assert event=='recovery'
    state,event=step(state,dict(status='VERIFIED'),360000,'ready'); assert event is None


def test_transient_notices_are_limited_across_flapping_episodes_and_restarts():
    state={}
    for at in [0,60000,120000]: state,event=step(state,gap(),at)
    assert event=='fault'
    for at in [180000,240000]: state,event=step(state,dict(status='VERIFIED'),at)
    state=deepcopy(state)  # durable state survives process restart
    for at in [300000,360000,420000]:
        state,event=step(state,gap(),at); assert event is None
    state,event=step(state,gap(),3720000); assert event=='fault'


def test_failed_delivery_does_not_acknowledge_fault_or_recovery():
    state={}
    for at in [0,60000]: state,event=step(state,gap(),at)
    state,event=advance(state,gap(),'gap',120000); assert event=='fault'
    state,event=advance(state,gap(),'gap',180000); assert event=='fault'
    state=delivered(state,event,'gap',180000)
    state,event=advance(state,dict(status='VERIFIED'),'ready',240000); assert event is None
    state,event=advance(state,dict(status='VERIFIED'),'ready',300000); assert event=='recovery'
    state,event=advance(state,dict(status='VERIFIED'),'ready',360000); assert event=='recovery'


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
