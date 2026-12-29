"""Offline acceptance metrics; no network or production fixtures."""
import hashlib
import importlib.util
import json
from pathlib import Path

MODULE = Path(__file__).parents[2] / 'scripts/risk_evidence_observation_report.py'
HOUR = 3_600_000


def load():
    assert MODULE.exists(), 'offline observation acceptance report required'
    spec = importlib.util.spec_from_file_location('observation_report', MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def point(at):
    raw = dict(totalWalletBalance='100', totalMarginBalance='101',
               totalUnrealizedProfit='1', availableBalance='90',
               assets=[dict(asset='USDT', walletBalance='100', unrealizedProfit='1')])
    row = dict(schema_version=1, account_id='default', account_mode='classic', uid_sha256='a'*64,
               identity_source='signed:GET /api/v3/account', source='signed:GET /fapi/v3/account',
               credential_fingerprint='b'*64, request_started_at_ms=at-100, observed_at_ms=at,
               timestamp_source='local_response_received', raw_snapshot=raw, raw_snapshot_sha256=digest(raw),
               status='PENDING_VERIFICATION', shadow_only=True, financial_evidence_verified=False,
               snapshot_checks_passed=True, reasons=[], wallet_balance_usdt='100',
               margin_balance_usdt='101', unrealized_pnl_usdt='1', available_balance_usdt='90')
    row['sample_id'] = digest(row)
    return row


def save(root, kind, name, row):
    target = root / kind / '2026-12-06' / (name + '.json')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(row))


def test_empty_and_short_windows_cannot_pass(tmp_path):
    m = load()
    r = m.build_report(tmp_path, start_ms=1000, end_ms=1000+24*HOUR,
                       minimum_hours=24, now_ms=1000+24*HOUR)
    assert r['status'] == 'insufficient'
    assert r['valid_sample_count'] == 0
    assert r['intervals']['maximum_seconds'] == 86400
    for at in range(1000, 1000+HOUR+1, 60000):
        save(tmp_path, 'classic-observations', str(at), point(at))
    r = m.build_report(tmp_path, start_ms=1000, end_ms=1000+HOUR, minimum_hours=24, now_ms=1000+HOUR)
    assert r['status'] == 'insufficient'


def test_complete_day_passes_sampling_only_and_deduplicates(tmp_path):
    m = load()
    start, end = 1000, 1000+24*HOUR
    for at in range(start, end+1, 60000):
        save(tmp_path, 'classic-observations', str(at), point(at))
    save(tmp_path, 'classic-observations', 'duplicate', point(start))
    r = m.build_report(tmp_path, start_ms=start, end_ms=end, minimum_hours=24, now_ms=end)
    assert r['status'] == 'pass'
    assert (r['first_observed_ms'], r['last_observed_ms']) == (start, end)
    assert r['valid_sample_count'] == 1441
    assert r['duplicate_count'] == 1
    assert r['intervals']['p99_seconds'] == 60
    assert r['financial_evidence_verified'] is False
    assert r['risk_health']['complete_success_telemetry'] is False


def test_boundary_gaps_are_counted_and_invalid_points_do_not_close_gaps(tmp_path):
    m = load()
    start, end = 1000, 1000+24*HOUR
    for at in range(start+360000, end-360000+1, 60000):
        save(tmp_path, 'classic-observations', str(at), point(at))
    bad = point(start)
    bad['raw_snapshot']['totalMarginBalance'] = '999'
    save(tmp_path, 'classic-observations', 'invalid', bad)
    save(tmp_path, 'risk-health', 'failure', dict(observed_ms=start+1000, status='BLOCKED_DATA',
         collection_error_code='TimeoutError', reasons=['collection_failed']))
    r = m.build_report(tmp_path, start_ms=start, end_ms=end, minimum_hours=24, now_ms=end)
    assert r['status'] == 'fail'
    assert r['invalid_sample_count'] == 1
    assert [g['kind'] for g in r['gaps_over_300_seconds']] == ['start_boundary', 'end_boundary']
    assert r['risk_health']['transport_failure_count'] == 1


def test_future_window_and_mixed_account_identity_cannot_pass(tmp_path):
    m = load()
    start, end = 1000, 1000+48*HOUR
    save(tmp_path, 'classic-observations', 'one', point(start))
    r = m.build_report(tmp_path, start_ms=start, end_ms=end, minimum_hours=48, now_ms=start)
    assert r['status'] == 'insufficient'
    other = point(start+60000)
    other['uid_sha256'] = 'c'*64
    other['sample_id'] = digest({k:v for k,v in other.items() if k != 'sample_id'})
    save(tmp_path, 'classic-observations', 'two', other)
    r = m.build_report(tmp_path, start_ms=start, end_ms=start+60000, minimum_hours=24, now_ms=end)
    assert r['status'] == 'fail'
    assert 'mixed_account_identity' in r['failure_reasons']


def test_resigned_invalid_balance_and_malformed_file_are_not_valid_facts(tmp_path):
    m = load()
    row = point(1000)
    row['raw_snapshot']['totalMarginBalance'] = '500'
    row['margin_balance_usdt'] = '500'
    row['raw_snapshot_sha256'] = digest(row['raw_snapshot'])
    row['sample_id'] = digest({k:v for k,v in row.items() if k != 'sample_id'})
    save(tmp_path, 'classic-observations', 'bad-balance', row)
    path = tmp_path / 'classic-observations' / 'broken.json'
    path.write_text('{')
    r = m.build_report(tmp_path, start_ms=1000, end_ms=1000+24*HOUR, minimum_hours=24, now_ms=1000+24*HOUR)
    assert r['status'] == 'fail'
    assert r['valid_sample_count'] == 0
    assert r['invalid_sample_count'] == 2


def test_observed_p99_and_internal_gaps_and_48_hour_requirement(tmp_path):
    m = load()
    start, end = 1000, 1000+24*HOUR
    for at in range(start, end+1, 60000):
        if start+600000 < at < start+960000:
            continue
        save(tmp_path, 'classic-observations', str(at), point(at))
    r = m.build_report(tmp_path, start_ms=start, end_ms=end, minimum_hours=48, now_ms=end)
    assert r['status'] == 'fail'
    assert 'observed_span_too_short' in r['insufficient_reasons']
    assert len(r['gaps_over_300_seconds']) == 1
    assert r['gaps_over_300_seconds'][0]['kind'] == 'observed_spacing'
    assert r['intervals']['observed_p99_seconds'] == 60


def test_cli_reads_local_files_without_writes(tmp_path):
    import subprocess
    import sys
    result = subprocess.run([sys.executable, str(MODULE), '--state-dir', str(tmp_path),
        '--start-ms', '1000', '--end-ms', str(1000+24*HOUR), '--minimum-hours', '24'],
        check=True, capture_output=True, text=True)
    assert json.loads(result.stdout)['status'] == 'insufficient'
    assert list(tmp_path.iterdir()) == []


def test_append_only_health_deduplicates_latest_pointer_and_rejects_nan(tmp_path):
    m = load()
    health = dict(account_id='default', request_started_ms=1000, observed_ms=2000,
                  status='BLOCKED_DATA', reasons=['classic_observation_failed:TimeoutError'])
    save(tmp_path, 'classic-observation-health', 'failure', health)
    (tmp_path / 'classic-observation-health.json').write_text(json.dumps(health))
    r = m.build_report(tmp_path, start_ms=1000, end_ms=1000+24*HOUR, minimum_hours=24, now_ms=1000+24*HOUR)
    assert r['risk_health']['record_count'] == 1
    assert r['risk_health']['transport_failure_count'] == 1
    assert 'latest_only_observation_health_may_omit_prior_failures' not in r['limitations']
    (tmp_path / 'risk-health').mkdir()
    (tmp_path / 'risk-health' / 'bad.json').write_text('{"observed_ms":2000,"value":NaN}')
    r = m.build_report(tmp_path, start_ms=1000, end_ms=1000+24*HOUR, minimum_hours=24, now_ms=1000+24*HOUR)
    assert r['status'] == 'fail'
    assert r['risk_health']['unreadable_records'] == ['risk-health/bad.json']
