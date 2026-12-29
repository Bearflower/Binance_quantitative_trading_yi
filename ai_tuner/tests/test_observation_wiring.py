"""An established identity pin decouples shadow capture from DB availability."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_tuner.monitor import evidence_jobs as jobs_module
from ai_tuner.monitor import classic_observation as observation_module

UID = 'a' * 64


def prepare(monkeypatch, tmp_path):
    jobs = jobs_module.EvidenceJobs(None, SimpleNamespace(use_unified_account=False), None,
        SimpleNamespace(send_alert=AsyncMock(return_value=True)),
        {'account_risk': {'budget': {'account_id': 'default'}}}, tmp_path)
    policy = AsyncMock(return_value=SimpleNamespace(exchange_uid_sha256=UID))
    capture = AsyncMock(return_value={'status': 'PENDING_VERIFICATION', 'shadow_only': True})
    monkeypatch.setattr(jobs_module, 'read_history_acceptance', policy)
    monkeypatch.setattr(observation_module, 'capture_classic_observation', capture)
    return jobs, policy, capture


@pytest.mark.asyncio
async def test_bound_capture_continues_without_database(monkeypatch, tmp_path):
    jobs, policy, capture = prepare(monkeypatch, tmp_path)
    await jobs.sample_classic_observation()
    policy.side_effect = TimeoutError('database unavailable')
    result = await jobs.sample_classic_observation()
    assert result['status'] == 'PENDING_VERIFICATION'
    assert policy.await_count == 1
    assert capture.await_count == 2
    assert capture.await_args.kwargs['expected_uid_sha256'] == UID


@pytest.mark.asyncio
async def test_cold_start_without_trusted_identity_stays_blocked(monkeypatch, tmp_path):
    jobs, policy, capture = prepare(monkeypatch, tmp_path)
    policy.side_effect = TimeoutError('database unavailable')
    result = await jobs.sample_classic_observation()
    assert result['status'] == 'BLOCKED_DATA'
    capture.assert_not_awaited()
    assert getattr(jobs, '_classic_observation_uid', None) is None


@pytest.mark.asyncio
async def test_bound_account_change_cannot_reuse_uid(monkeypatch, tmp_path):
    jobs, policy, capture = prepare(monkeypatch, tmp_path)
    await jobs.sample_classic_observation()
    jobs.budget['account_id'] = 'different-account'
    result = await jobs.sample_classic_observation()
    assert result['status'] == 'BLOCKED_DATA'
    assert capture.await_count == 1


@pytest.mark.asyncio
async def test_risk_timeout_does_not_stop_shadow_sampler(monkeypatch, tmp_path):
    jobs, policy, capture = prepare(monkeypatch, tmp_path)
    started = asyncio.Event()
    async def attribution_stall(budget, *, stages):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(jobs, '_capture_classic_risk', attribution_stall)
    monkeypatch.setattr(jobs, '_notify_risk', AsyncMock())
    monkeypatch.setattr(jobs_module, 'CLASSIC_SAMPLE_TIMEOUT_SECONDS', .02)
    risk_task = asyncio.create_task(jobs.sample_risk())
    await started.wait()
    observation = await jobs.sample_classic_observation()
    risk = await risk_task
    assert observation['status'] == 'PENDING_VERIFICATION'
    assert 'classic_risk_collection_failed:TimeoutError' in risk['reasons']
    assert capture.await_count == 1


def test_startup_retains_account_breach_without_active_policy(monkeypatch, tmp_path):
    import json
    jobs, _, _ = prepare(monkeypatch, tmp_path)
    jobs.budget['budget_id'] = 'original'
    jobs.state_dir.mkdir(parents=True)
    breach = dict(account_id='default', max_drawdown_ratio='.06', as_of_ms=100)
    (jobs.state_dir / 'account-risk-latest.json').write_text(json.dumps(dict(
        account_id='default', status='SAFETY_REVIEW', known_breach=breach, as_of_ms=100)))
    result = jobs.latest_risk()
    assert result['status'] == 'SAFETY_REVIEW'
    assert result['known_breach'] == breach
    assert 'account_risk_latest_unverified' in result['reasons']


@pytest.mark.parametrize('stored_account,status', [('different-account', 'SAFETY_REVIEW'),
                                                  ('default', 'VERIFIED_WITH_ACCEPTED_HISTORY')])
def test_no_policy_cannot_restore_unrelated_breach_or_ready(monkeypatch, tmp_path, stored_account, status):
    import json
    jobs, _, _ = prepare(monkeypatch, tmp_path)
    jobs.budget['budget_id'] = 'original'
    jobs.state_dir.mkdir(parents=True)
    (jobs.state_dir / 'account-risk-latest.json').write_text(json.dumps(dict(
        account_id=stored_account, status=status, known_breach=(dict(account_id=stored_account,
            max_drawdown_ratio='.06') if status == 'SAFETY_REVIEW' else None), as_of_ms=100)))
    result = jobs.latest_risk()
    assert result['status'] == 'BLOCKED_DATA'
    assert result.get('known_breach') is None


@pytest.mark.asyncio
async def test_failed_observation_keeps_each_immutable_health_event(monkeypatch, tmp_path):
    import json
    jobs, policy, _ = prepare(monkeypatch, tmp_path)
    policy.side_effect = TimeoutError('never persist signed request secrets')
    monkeypatch.setattr(jobs_module.time, 'time', lambda: 1000.0)
    await jobs.sample_classic_observation()
    await jobs.sample_classic_observation()
    events = list(jobs.state_dir.glob('classic-observation-health/*/*.json'))
    assert len(events) == 2
    for event in events:
        payload = json.loads(event.read_text())
        assert payload['account_id'] == 'default'
        assert payload['request_started_at_ms'] == payload['observed_ms'] == 1000000
        assert payload['observed_at_ms'] == 1000000
        assert payload['reasons'] == ['classic_observation_failed:TimeoutError']
        assert 'secrets' not in event.read_text()
    assert json.loads((jobs.state_dir / 'classic-observation-health.json').read_text()) == payload
