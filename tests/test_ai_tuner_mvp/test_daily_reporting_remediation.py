import asyncio
import datetime as dt
import json
from unittest.mock import AsyncMock

from ai_tuner.ops import hrs_observation as obs
from ai_tuner.ops import log_retention_check as logs
from strategies.hrs import acceptance_report as ar

NOW = dt.datetime(2026, 12, 4, 1, tzinfo=dt.timezone.utc)


def test_financial_and_engineering_counts_are_independent(monkeypatch):
    samples = [dict(status='RECONCILED', engineering_status='READY') for _ in range(5)]
    samples[0].update(engineering_status='PENDING', engineering_checks={'protection': {'status': 'FAILED'}})
    r = dict(generated_at=NOW.isoformat(), database_snapshot_coherent=True,
             technical=dict(consecutive_complete_hours=0, required_complete_hours=24,
                            hourly_slots=[dict(modes={'unknown': {'denial_reasons': {'legacy_pause': 1}}})]),
             financial=dict(samples=samples, required_lifecycles=5, observed_closed_lifecycles=9))
    monkeypatch.setattr(obs, 'output', lambda *a, **k: json.dumps(r))
    text, issues = obs.acceptance(NOW)
    assert '财务对账闭仓 5/5' in text and '工程证据 4/5' in text
    assert '风控暂停扫描 1 次' in text and '连续完整小时证据未达标' in issues
    assert '闭仓待对账' not in issues and any('工程' in x for x in issues)


def test_mode_net_uses_canonical_cash_and_exact_identity_only():
    life = dict(symbol='BTCUSDT', opening_trade_id='1', opened_at=(NOW-dt.timedelta(hours=2)).isoformat(),
                closed_at=(NOW-dt.timedelta(hours=1)).isoformat())
    old = {'modes': {k: {'live': {'lifecycles': []}} for k in ('standard', 'emm', 'semi_emm', 'lv_rm', 'unknown')}}
    old['modes']['standard']['live']['lifecycles'] = [dict(life, net_usdt='999')]
    canonical = dict(account_id='default', generated_at=NOW.isoformat(), database_snapshot_coherent=True,
                     financial=dict(status='READY', reasons=[], research_lifecycles=[dict(life, status='RECONCILED', net_income_usdt='-1.25')]))
    text, issues = obs.canonical_modes(old, canonical, NOW)
    assert 'standard 1/1 笔 -1.25' in text and '999' not in text and not issues
    canonical['generated_at'] = (NOW-dt.timedelta(minutes=14)).isoformat()
    assert 'standard 1/1 笔 -1.25' in obs.canonical_modes(old, canonical, NOW)[0]
    canonical['generated_at'] = (NOW-dt.timedelta(minutes=21)).isoformat()
    assert obs.canonical_modes(old, canonical, NOW)[1]
    canonical['generated_at'] = NOW.isoformat()
    # Ambiguous mode ownership cannot become standard or lose cash.
    old['modes']['emm']['live']['lifecycles'] = [dict(life)]
    text, issues = obs.canonical_modes(old, canonical, NOW)
    assert 'unknown 1/1 笔 -1.25' in text and issues
    canonical['database_snapshot_coherent'] = False
    text, issues = obs.canonical_modes(old, canonical, NOW)
    assert '-1.25' not in text and issues


def test_transient_income_writer_retries_new_snapshot_and_durable_pending_stays_blocked(monkeypatch):
    blocked = dict(database_snapshot_coherent=False, source_error_type='IncomeIntegrityBlocked')
    ready = dict(database_snapshot_coherent=True)
    monkeypatch.setattr(ar.asyncio, 'sleep', AsyncMock())
    reader = AsyncMock(side_effect=[blocked, ready])
    monkeypatch.setattr(ar, 'build_report', reader)
    assert asyncio.run(ar.build_report_after_ingestion(object())) is ready
    assert reader.await_count == 2
    reader = AsyncMock(return_value=blocked)
    monkeypatch.setattr(ar, 'build_report', reader)
    assert asyncio.run(ar.build_report_after_ingestion(object())) is blocked
    assert reader.await_count == 3
    reader = AsyncMock(return_value=dict(database_snapshot_coherent=False, source_error_type='ValueError'))
    monkeypatch.setattr(ar, 'build_report', reader)
    asyncio.run(ar.build_report_after_ingestion(object()))
    assert reader.await_count == 1


def test_journal_budget_follows_resolved_policy_without_deleting_history():
    data = dict(now=NOW, rows=[], configured=set(), free=12_000_000_000, journal='3.0G',
                journal_config='[Journal]\nStorage=persistent\nSystemMaxUse=8G\nSystemKeepFree=5G\nMaxRetentionSec=21day\n')
    assert logs.evaluate(data) == []
    data['journal'] = '7.3G'
    assert any('90%' in i for i in logs.evaluate(data))
    data['journal_config'] += 'SystemMaxUse=2G\n'
    data['journal'] = '1.9G'
    assert any('90%' in i for i in logs.evaluate(data))
    data['journal_config'] = ''
    assert any('策略' in i for i in logs.evaluate(data))
