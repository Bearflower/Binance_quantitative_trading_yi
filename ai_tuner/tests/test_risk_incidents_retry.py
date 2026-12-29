"""仅使用合成采样、临时目录和本地假发送器。"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_tuner.monitor import evidence_jobs as jobs
from ai_tuner.monitor.risk_incidents import advance_events, delivered_event


def blocked(*reasons):
    return dict(status='BLOCKED_DATA', account_id='default', reasons=list(reasons))


def healthy(stamp):
    return dict(status='VERIFIED', account_id='default', as_of_ms=stamp, budget_id='budget', max_drawdown_ratio='0.004')


def sender(path, send):
    config = {'account_risk': {'event_notifications_v2': True, 'budget': {'account_id': 'default', 'budget_id': 'budget'}}}
    return jobs.EvidenceJobs(None, None, None, SimpleNamespace(send_alert=send), config, path)


def read_state(path):
    return json.loads((path / 'account-risk-incident.json').read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize('result', [False, None, TimeoutError('private-url'), asyncio.CancelledError()])
async def test_restart_after_disappearing_fault_preserves_sanitized_original(tmp_path, monkeypatch, result):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    source = dict(blocked('current_income_attribution_pending'), max_drawdown_ratio='.072',
                  limit_ratio='0.05', evidence={'url': 'private-url'}, collection_error_code=-2015,
                  income_attribution=dict(pending=[dict(reason='unknown_order_owner', symbol='BTCUSDT',
                                                         evidence='private-proof')]))
    original = deepcopy(source)
    first = AsyncMock(return_value=result)
    if isinstance(result, BaseException):
        first.side_effect = result
        with pytest.raises(type(result)):
            await sender(tmp_path, first)._notify_risk(source)
    else:
        await sender(tmp_path, first)._notify_risk(source)
    assert source == original
    record, = read_state(tmp_path)['incidents'].values()
    expected = 'failed' if result is False else 'unknown'
    assert not record['fault_delivered'] and record['delivery_status'] == expected
    health, = (tmp_path / 'risk-health').rglob('*.json')
    audit = json.loads(health.read_text())
    assert audit['notice_' + expected + '_ids'] == audit['notice_event_ids']
    assert not audit['notice_delivered_ids']
    assert all('private-' not in path.read_text() for path in tmp_path.rglob('*.json'))
    clock[0] += 60
    retry = AsyncMock(return_value=True)
    await sender(tmp_path, retry)._notify_risk(healthy(clock[0]*1000))
    assert retry.await_args == first.await_args
    message = retry.await_args.args[1]
    assert all(s in message for s in ['BLOCKED_DATA', '.072', 'BTCUSDT', '-2015', 'unknown_order_owner'])
    assert 'VERIFIED' not in message and '.004' not in message and 'private-' not in message
    record, = read_state(tmp_path)['incidents'].values()
    assert record['fault_delivered'] and not record.get('pending_event')
    for _ in range(3):
        clock[0] += 60
        await sender(tmp_path, retry)._notify_risk(healthy(clock[0]*1000))
    assert retry.await_count == 2
    assert f"{record['incident_id']}:1000000:recovery" in retry.await_args.args[1]


@pytest.mark.asyncio
async def test_all_faults_persist_before_send_and_partial_ack_holds_account_recovery(tmp_path, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])

    async def inspect_pending(*args, **kwargs):
        rows = list(read_state(tmp_path)['incidents'].values())
        assert sorted(row['delivery_status'] for row in rows) == ['pending', 'unknown']
        assert all(row['pending_event']['kind'] == 'fault' for row in rows)
        return True

    first = AsyncMock(side_effect=inspect_pending)
    async def send(*args, **kwargs):
        return await first(*args, **kwargs) if not first.await_count else False

    await sender(tmp_path, send)._notify_risk(blocked('owner_conflict', 'account_identity_mismatch'))
    retry = AsyncMock(side_effect=[False, False, True, False, True])
    for _ in range(7):
        clock[0] += 60
        await sender(tmp_path, retry)._notify_risk(healthy(clock[0]*1000))
    assert retry.await_count == 5
    assert all('account_identity_mismatch' in call.args[1] for call in retry.await_args_list[:3])
    assert retry.await_args_list[-2] == retry.await_args_list[-1]
    for row in read_state(tmp_path)['incidents'].values():
        assert row['recovery_delivered']
        assert f"{row['incident_id']}:1000000:recovery" in retry.await_args.args[1]


def test_stale_ack_cannot_close_reopened_fault_or_cancelled_recovery():
    risk = blocked('owner_conflict')
    state, (fault,) = advance_events({}, risk, 0)
    state = delivered_event(state, fault, 0)
    state, _ = advance_events(state, healthy(60000), 60000)
    state, (old_recovery,) = advance_events(state, healthy(120000), 120000)
    state, events = advance_events(state, risk, 180000)
    assert events == []
    assert not state['incidents'][fault['incident_id']].get('pending_event')
    assert delivered_event(state, old_recovery, 180000) == state
    state, events = advance_events(state, healthy(240000), 240000)
    assert events == []
    state, (recovery,) = advance_events(state, healthy(300000), 300000)
    assert delivered_event(state, old_recovery, 300000) == state
    state = delivered_event(state, recovery, 300000)
    state, (new_fault,) = advance_events(state, risk, 360000)
    assert new_fault['incident_id'] == fault['incident_id']
    for stale in [fault, recovery, dict(new_fault, kind='recovery'), dict(new_fault, incident_id='unknown')]:
        assert delivered_event(state, stale, 360000) == state
    state = delivered_event(state, new_fault, 360000)
    assert delivered_event(state, new_fault, 420000) == state


def test_transient_retry_survives_new_breach_and_holds_both_recoveries_for_fifteen_minutes():
    state = {}
    for stamp in [0, 60000, 120000]:
        state, events = advance_events(state, blocked('classic_risk_collection_failed:TimeoutError'), stamp)
    transient, = events
    state, events = advance_events(json.loads(json.dumps(state)), dict(
        status='SAFETY_REVIEW', account_id='default', known_breach={'ratio': '.07'}), 180000)
    assert transient in events and len(events) == 2
    for event in events:
        state = delivered_event(state, event, 180000)
    for stamp in range(240000, 1140000, 60000):
        state, events = advance_events(state, healthy(stamp), stamp)
        assert events == []
    state, events = advance_events(state, healthy(1140000), 1140000)
    assert {event['issue_type'] for event in events} == {'data_unavailable', 'known_breach'}
    assert all(event['kind'] == 'recovery' for event in events)
    state, events = advance_events(state, healthy(1140000), 1200000)
    assert events == []
    assert all(not r.get('pending_event') for r in state['incidents'].values())


def test_pending_fault_never_borrows_another_accounts_observation():
    state, events = advance_events({}, blocked('owner_conflict'), 0)
    state, other = advance_events(state, dict(healthy(60000), account_id='other'), 60000)
    assert not other
    state, retry = advance_events(state, healthy(120000), 120000)
    assert retry == events


@pytest.mark.asyncio
async def test_remote_success_with_failed_receipt_write_reuses_same_event(tmp_path, monkeypatch):
    original = jobs.atomic_report

    def fail_receipt(path, value):
        if path.name == 'account-risk-incident.json' and any(
                row['fault_delivered'] for row in value['incidents'].values()):
            raise OSError('合成回执写盘失败')
        original(path, value)

    monkeypatch.setattr(jobs, 'atomic_report', fail_receipt)
    send = AsyncMock(return_value=True)
    with pytest.raises(OSError, match='合成回执'):
        await sender(tmp_path, send)._notify_risk(blocked('owner_conflict'))
    record, = read_state(tmp_path)['incidents'].values()
    assert record['delivery_status'] == 'unknown' and not record['fault_delivered']
    audit, = (tmp_path / 'risk-health').rglob('*.json')
    health = json.loads(audit.read_text())
    assert health['notice_unknown_ids'] == health['notice_event_ids'] and not health['notice_delivered']
    monkeypatch.setattr(jobs, 'atomic_report', original)
    await sender(tmp_path, send)._notify_risk(healthy(60000))
    assert send.await_count == 2 and send.await_args_list[0] == send.await_args_list[1]


@pytest.mark.asyncio
async def test_exception_in_one_fault_does_not_starve_the_other(tmp_path):
    send = AsyncMock(side_effect=[TimeoutError('private-url'), True, True])
    with pytest.raises(TimeoutError):
        await sender(tmp_path, send)._notify_risk(blocked('owner_conflict', 'account_identity_mismatch'))
    records = {record['issue_type']: record for record in read_state(tmp_path)['incidents'].values()}
    assert records['owner_conflict']['delivery_status'] == 'unknown'
    assert records['account_identity_mismatch']['fault_delivered']
    await sender(tmp_path, send)._notify_risk(healthy(60000))
    assert send.await_count == 3 and send.await_args_list[0] == send.await_args_list[-1]


@pytest.mark.parametrize('observations,expected', [(1, False), (2, False), (3, True)])
def test_old_v2_without_pending_payload_replays_only_due_faults(observations, expected):
    state = {}
    for minute in range(observations):
        state, _ = advance_events(state, blocked('classic_risk_collection_failed:TimeoutError'), minute*60000)
    record, = state['incidents'].values()
    record.pop('pending_event', None)
    record.pop('delivery_status', None)
    state, events = advance_events(state, healthy(240000), 240000)
    assert bool(events) is expected
    if expected:
        event, = events
        assert event['first_seen_ms'] == 0 and event['last_seen_ms'] == 120000
        assert event['context']['status'] == 'UNKNOWN'
        assert event['context']['max_drawdown_ratio'] is None
        assert event['kind'] == 'fault'


def test_raw_inputs_never_become_retry_context_or_public_identity():
    raw = 'https://private.example/?token=secret'
    summary = dict(blocked('current_income_attribution_pending', 'classic_sampling_gap'),
                   unresolved_sampling_gap_through_ms=1234, unresolved_sampling_gap_from_ms=raw,
                   max_drawdown_ratio=raw, limit_ratio=raw, collection_error_code=raw,
                   income_attribution=dict(pending=[dict(reason=raw, symbol=raw, evidence=raw)]))
    state, events = advance_events({}, summary, 0)
    assert len(events) == 2 and 'private.example' not in json.dumps([state, events])
    assert all(event['context']['max_drawdown_ratio'] is None for event in events)


def test_migrating_escalated_v1_keeps_original_account_and_transient_hold():
    from ai_tuner.monitor.risk_incidents import notification_signature

    state = dict(version=1, active_alert=True, transient_episode_open=True, alert_account='default',
                 alert_signature=notification_signature(dict(status='SAFETY_REVIEW', known_breach={'ratio': '.06'})),
                 last_delivered_ms=0)
    for stamp in range(60000, 1080000, 60000):
        state, events = advance_events(state, dict(healthy(stamp), account_id='other'), stamp)
        assert not events
    for stamp in range(1080000, 1980000, 60000):
        state, events = advance_events(state, healthy(stamp), stamp)
        assert not events
    state, events = advance_events(state, healthy(1980000), 1980000)
    assert [event['kind'] for event in events] == ['recovery']


@pytest.mark.asyncio
@pytest.mark.parametrize('v2', [False, True])
@pytest.mark.parametrize('invalid', ['repeat', 'reversed', 'missing', 'stale', 'future', 'account', 'budget'])
async def test_ordinary_recovery_needs_fresh_distinct_samples(tmp_path, monkeypatch, v2, invalid):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    job = sender(tmp_path, send)
    job.config['account_risk']['event_notifications_v2'] = v2
    await job._notify_risk(blocked('owner_conflict'))
    clock[0] += 60
    await job._notify_risk(healthy(1060000))
    clock[0] += 60
    sample = healthy(1120000)
    if invalid == 'account':
        sample['account_id'] = 'other'
    elif invalid == 'budget':
        sample['budget_id'] = 'other'
    else:
        sample['as_of_ms'] = dict(repeat=1060000, reversed=1059000, missing=None,
                                  stale=999999, future=1120001)[invalid]
    await job._notify_risk(sample)
    assert send.await_count == 1
    for minute in (1, 2):
        clock[0] += 60
        await job._notify_risk(healthy(clock[0]*1000))
        assert send.await_count == (2 if minute == 2 else 1)


def classic_sample(stamp, revision=1, digest='a'*64):
    return dict(status='VERIFIED_WITH_ACCEPTED_HISTORY', account_mode='classic', account_id='default',
                budget_id=f'default-classic-{revision}', as_of_ms=stamp, policy_revision=revision,
                acceptance_sha256=digest, financial_evidence_verified=True,
                income_attribution=dict(ready=True, account_id='default', receipt_sha256=digest,
                                        coverage_end_ms=stamp-1000))


@pytest.mark.asyncio
@pytest.mark.parametrize('v2', [False, True])
@pytest.mark.parametrize('change', ['revision', 'receipt', 'no_policy', 'wrong_policy', 'wrong_account',
                                    'no_verification', 'no_ready', 'no_receipt', 'no_revision',
                                    'wrong_owner', 'wrong_digest', 'bad_watermark', 'pm_fallback'])
async def test_classic_recovery_needs_one_current_policy_and_verified_run(tmp_path, monkeypatch, v2, change):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    job = sender(tmp_path, send)
    job.config['account_risk']['event_notifications_v2'] = v2
    job.classic = True
    policy = SimpleNamespace(account_id='default', revision=1, receipt_sha256='a'*64)
    job._classic_policy = policy
    for _ in range(3):
        await job._notify_risk(blocked('classic_risk_collection_failed:TimeoutError'))
        clock[0] += 60
    for _ in range(15):
        await job._notify_risk(classic_sample(clock[0]*1000))
        clock[0] += 60
    assert send.await_count == 1
    sample = classic_sample(clock[0]*1000)
    if change == 'revision':
        policy.revision = 2
        sample = classic_sample(clock[0]*1000, 2)
    elif change == 'receipt':
        policy.receipt_sha256 = 'b'*64
        sample = classic_sample(clock[0]*1000, digest='b'*64)
    elif change == 'no_policy':
        job._classic_policy = None
    elif change == 'wrong_policy':
        job._classic_policy = SimpleNamespace(account_id='default', revision=2, receipt_sha256='b'*64)
    elif change == 'wrong_account':
        job._classic_policy = SimpleNamespace(account_id='other', revision=1, receipt_sha256='a'*64)
    elif change == 'no_verification':
        sample.pop('financial_evidence_verified')
    elif change == 'no_receipt':
        sample.pop('acceptance_sha256')
    elif change == 'no_revision':
        sample.pop('policy_revision')
    elif change == 'no_ready':
        sample['income_attribution'].pop('ready')
    elif change == 'wrong_owner':
        sample['income_attribution']['account_id'] = 'other'
    elif change == 'wrong_digest':
        sample['income_attribution']['receipt_sha256'] = 'b'*64
    elif change == 'bad_watermark':
        sample['income_attribution']['coverage_end_ms'] = clock[0]*1000-120001
    elif change == 'pm_fallback':
        sample = healthy(clock[0]*1000)
    await job._notify_risk(sample)
    assert send.await_count == 1
    job._classic_policy = policy
    for minute in range(1, 17):
        clock[0] += 60
        await job._notify_risk(classic_sample(clock[0]*1000, policy.revision, policy.receipt_sha256))
        due = 15 if change in ('receipt', 'revision') else 16
        assert send.await_count == 1 + (minute >= due)


@pytest.mark.asyncio
async def test_competing_fault_persists_and_holder_drains_without_next_tick(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await release.wait()
        return True

    send = AsyncMock(side_effect=slow)
    first = asyncio.create_task(sender(tmp_path, send)._notify_risk(blocked('owner_conflict')))
    await started.wait()
    other = AsyncMock(return_value=True)
    try:
        await asyncio.wait_for(sender(tmp_path, other)._notify_risk(
            dict(blocked('account_identity_mismatch'), evidence='private-proof')), .5)
        other.assert_not_awaited()
        assert all(b'private-proof' not in path.read_bytes() for path in tmp_path.rglob('*') if path.is_file())
    finally:
        release.set()
        await first
    assert send.await_count == 2
    assert 'account_identity_mismatch' in send.await_args.args[1]
    assert all(row['fault_delivered'] for row in read_state(tmp_path)['incidents'].values())


@pytest.mark.asyncio
async def test_restart_drains_fifo_before_any_recovery(tmp_path, monkeypatch):
    import fcntl
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    await sender(tmp_path, send)._notify_risk(blocked('owner_conflict'))
    with (tmp_path/'account-risk-incident.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for sample in (healthy(1060000), healthy(1120000), blocked('new_failure'), blocked('other_failure')):
            clock[0] += 60
            await sender(tmp_path, send)._notify_risk(sample)
        assert send.await_count == 1
    clock[0] += 60
    await sender(tmp_path, send)._notify_risk(healthy(clock[0]*1000))
    assert send.await_count == 3
    for name, call in zip(('owner_conflict', 'new_failure', 'other_failure'), send.await_args_list):
        assert name in call.args[1] and '恢复' not in call.args[0]
    clock[0] += 60
    await sender(tmp_path, send)._notify_risk(healthy(clock[0]*1000))
    assert send.await_count == 4 and '恢复' in send.await_args.args[0]


@pytest.mark.asyncio
async def test_restart_between_checkpoint_and_dequeue_counts_observation_once(tmp_path, monkeypatch):
    from ai_tuner.monitor import risk_incidents as incidents
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    with monkeypatch.context() as patch:
        def crash(*args):
            raise OSError('dequeue interrupted')
        patch.setattr(incidents._ObservationQueue, 'remove', crash)
        with pytest.raises(OSError, match='dequeue interrupted'):
            await sender(tmp_path, send)._notify_risk(blocked('classic_risk_collection_failed:TimeoutError'))
    clock[0] += 120
    await sender(tmp_path, send)._notify_risk(blocked('classic_risk_collection_failed:TimeoutError'))
    send.assert_not_awaited()
    record, = read_state(tmp_path)['incidents'].values()
    assert record['failure_count'] == 2
    clock[0] += 60
    await sender(tmp_path, send)._notify_risk(blocked('classic_risk_collection_failed:TimeoutError'))
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_preflight_rechecks_competing_fault_after_checkpoint(tmp_path, monkeypatch):
    from ai_tuner.monitor.risk_incidents import observation_queue, prepare_observation
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    job = sender(tmp_path, send)
    await job._notify_risk(blocked('owner_conflict'))
    clock[0] += 60
    await job._notify_risk(healthy(clock[0]*1000))
    original = jobs.atomic_report
    injected = []

    def race(path, value):
        original(path, value)
        if not injected and any(record.get('delivery_status') == 'unknown'
                                for record in value.get('incidents', {}).values()):
            injected.append(True)
            with observation_queue(tmp_path) as queue:
                queue.append(prepare_observation(blocked('late_failure'), clock[0]*1000, job._notice_authority()))

    monkeypatch.setattr(jobs, 'atomic_report', race)
    clock[0] += 60
    await job._notify_risk(healthy(clock[0]*1000))
    assert injected and send.await_count == 2
    assert 'late_failure' in send.await_args.args[1]
    assert not any(row['recovery_delivered'] for row in read_state(tmp_path)['incidents'].values())


@pytest.mark.asyncio
@pytest.mark.parametrize('v2', [False, True])
async def test_recovery_preflight_rejects_ageing_out_during_checkpoint(tmp_path, monkeypatch, v2):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    job = sender(tmp_path, send)
    job.config['account_risk']['event_notifications_v2'] = v2
    await job._notify_risk(blocked('owner_conflict'))
    clock[0] += 60
    await job._notify_risk(healthy(clock[0]*1000))
    original = jobs.atomic_report

    def slow(path, value):
        original(path, value)
        if path.name == 'account-risk-incident.json':
            clock[0] += 121

    monkeypatch.setattr(jobs, 'atomic_report', slow)
    clock[0] += 60
    await job._notify_risk(healthy(clock[0]*1000))
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_queued_samples_are_rechecked_against_consumers_policy(tmp_path, monkeypatch):
    import fcntl
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    original = sender(tmp_path, send)
    original.classic = True
    original._classic_policy = SimpleNamespace(account_id='default', revision=1, receipt_sha256='a'*64)
    await original._notify_risk(blocked('owner_conflict'))
    with (tmp_path/'account-risk-incident.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        clock[0] += 60
        await original._notify_risk(classic_sample(clock[0]*1000))
    restarted = sender(tmp_path, send)
    restarted.classic = True
    restarted._classic_policy = SimpleNamespace(account_id='default', revision=2, receipt_sha256='b'*64)
    clock[0] += 60
    await restarted._notify_risk(classic_sample(clock[0]*1000))
    record, = read_state(tmp_path)['incidents'].values()
    assert record['healthy_count'] == 0 and record['recovery_binding'] is None
    for minute in (1, 2):
        clock[0] += 60
        await restarted._notify_risk(classic_sample(clock[0]*1000, 2, 'b'*64))
        assert send.await_count == minute


@pytest.mark.asyncio
@pytest.mark.parametrize('v2', [False, True])
async def test_vintage_checkpoint_cannot_reuse_unbound_healthy_count(tmp_path, monkeypatch, v2):
    clock = [1000]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    send = AsyncMock(return_value=True)
    job = sender(tmp_path, send)
    job.config['account_risk']['event_notifications_v2'] = v2
    await job._notify_risk(blocked('owner_conflict'))
    state = read_state(tmp_path)
    record = next(iter(state['incidents'].values())) if v2 else state
    for key in list(record):
        if key.startswith('recovery_') and key != 'recovery_delivered':
            record.pop(key)
    record.update(healthy_count=10, first_healthy_ms=1000000)
    jobs.atomic_report(tmp_path/'account-risk-incident.json', state)
    for minute in (1, 2):
        clock[0] += 60
        await job._notify_risk(healthy(clock[0]*1000))
        assert send.await_count == minute


@pytest.mark.asyncio
async def test_directory_sync_failure_must_not_remove_observation(tmp_path, monkeypatch):
    import os, stat
    from ai_tuner.monitor.risk_incidents import observation_queue
    real = os.fsync
    def fail_parent(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('模拟目录同步中断')
        return real(fd)
    monkeypatch.setattr(jobs.os, 'fsync', fail_parent)
    send = AsyncMock(return_value=True)
    for _ in range(2):
        with pytest.raises(OSError, match='模拟目录同步中断'):
            await sender(tmp_path,send)._notify_risk(blocked('owner_conflict'))
        with observation_queue(tmp_path) as queue:
            assert queue.first()[0] == read_state(tmp_path)['observation_token']
    send.assert_not_awaited()
    monkeypatch.setattr(jobs.os,'fsync',real)
    await sender(tmp_path,send)._notify_risk(healthy(60000))
    send.assert_awaited_once()
    with observation_queue(tmp_path) as queue:
        assert not queue.pending()


@pytest.mark.asyncio
@pytest.mark.parametrize('upgrade',[True,False])
async def test_legacy_cancelled_fault_is_retried_before_health(tmp_path, monkeypatch, upgrade):
    now = [1000]
    monkeypatch.setattr(jobs.time,'time',lambda: now[0])
    old = sender(tmp_path,AsyncMock(side_effect=asyncio.CancelledError()))
    old.config['account_risk']['event_notifications_v2'] = False
    with pytest.raises(asyncio.CancelledError):
        await old._notify_risk(dict(blocked('owner_conflict'), evidence='do-not-persist'))
    assert 'do-not-persist' not in json.dumps(read_state(tmp_path))
    send = AsyncMock(return_value=True)
    restarted = sender(tmp_path, send)
    restarted.config['account_risk']['event_notifications_v2'] = upgrade
    now[0] += 60
    await restarted._notify_risk(healthy(now[0]*1000))
    send.assert_awaited_once()
    assert 'owner_conflict' in send.await_args.args[1]
    assert '恢复' not in send.await_args.args[0]
    for minute in (2,3,4):
        now[0] = 1000 + minute*60
        await restarted._notify_risk(healthy(now[0]*1000))
    assert send.await_count == 2 and '恢复' in send.await_args.args[0]


@pytest.mark.asyncio
async def test_legacy_delayed_transient_receipt_cannot_replace_new_safety_fault(tmp_path,monkeypatch):
    now = [1000]
    monkeypatch.setattr(jobs.time,'time',lambda: now[0])
    send = AsyncMock(side_effect=[False,True,True,True])
    job = sender(tmp_path,send)
    job.config['account_risk']['event_notifications_v2'] = False
    for _ in range(3):
        await job._notify_risk(blocked('classic_risk_collection_failed:TimeoutError'))
        now[0] += 60
    assert send.await_count == 1
    fault = dict(blocked('known_breach'),status='SAFETY_REVIEW')
    await job._notify_risk(fault)
    assert send.await_count == 3
    assert 'SAFETY_REVIEW' in send.await_args_list[1].args[1] and '历史补发' in send.await_args_list[2].args[1]
    state = read_state(tmp_path)
    assert state['transient_episode_open'] and not state['alert_transient']
    assert 'SAFETY_REVIEW' in state['alert_signature']
    now[0] += 60
    await job._notify_risk(fault)
    for i in range(16):
        now[0] += 60
        await job._notify_risk(healthy(now[0]*1000))
        assert send.await_count == (4 if i==15 else 3)


@pytest.mark.asyncio
async def test_upgrade_preserves_independent_legacy_retries_for_same_category(tmp_path,monkeypatch):
    now = [1000]
    monkeypatch.setattr(jobs.time,'time',lambda: now[0])
    job = sender(tmp_path,AsyncMock(return_value=False))
    job.config['account_risk']['event_notifications_v2'] = False
    for reason in ('classic_risk_collection_failed:TimeoutError','classic_risk_collection_failed:ConnectionError'):
        for _ in range(3):
            await job._notify_risk(blocked(reason))
            now[0] += 60
    assert len(read_state(tmp_path)['pending_faults'])==2
    send = AsyncMock(return_value=True)
    await sender(tmp_path,send)._notify_risk(healthy(now[0]*1000))
    assert send.await_count==2
    assert all('旧版历史补发' in call.args[1] for call in send.await_args_list)
    assert len(read_state(tmp_path)['incidents'])==2


@pytest.mark.asyncio
async def test_legacy_distinct_rejections_and_duplicate_health(tmp_path, monkeypatch):
    send = AsyncMock(return_value=True)
    worker = sender(tmp_path, send)
    worker.config['account_risk']['event_notifications_v2'] = False
    for tick, symbol in enumerate(('ETHUSDT', 'BNBUSDT', 'ETHUSDT'), 1):
        monkeypatch.setattr(jobs.time, 'time', lambda: 1000 + tick)
        sample = dict(blocked('current_income_attribution_pending'),
                      income_attribution=dict(rejected=[dict(reason='unknown_order_owner',
                                                            symbol=symbol, payload='private')]))
        await worker._notify_risk(sample)
    assert send.await_count == 2
    assert 'private' not in str(send.await_args_list)
    reports = sorted((tmp_path / 'risk-health').glob('*/*.json'))
    assert [json.loads(p.read_text())['notice_event'] for p in reports] == ['fault', 'fault', None]
    assert json.loads(reports[-1].read_text())['symbols'] == ['ETHUSDT']
    await worker._notify_risk(dict(sample, known_breach={'ratio': '0.06'}))
    assert send.await_count == 3
    assert 'known_breach' in str(send.await_args)


@pytest.mark.asyncio
async def test_pending_becomes_rejected_without_changing_symbol(tmp_path):
    send = AsyncMock(return_value=True)
    worker = sender(tmp_path, send)
    worker.config['account_risk']['event_notifications_v2'] = False
    detail = dict(reason='unknown_order_owner', symbol='ETHUSDT')
    for key in ('pending', 'rejected', 'rejected'):
        await worker._notify_risk(dict(blocked('current_income_attribution_pending'),
                                       income_attribution={key: [detail]}))
    assert send.await_count == 2
    assert '核验已拒绝' in str(send.await_args)
