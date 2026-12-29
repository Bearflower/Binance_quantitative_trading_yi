"""Synthetic classic shadow spool only."""
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from scripts.risk_evidence_observation_report import _digest


MIDNIGHT = 1_799_971_200_000 // 86_400_000 * 86_400_000
IDENTITY = dict(account_id='private-name', expected_uid_sha256='e'*64)
GAP = dict(start_ms=MIDNIGHT-200_000, end_ms=MIDNIGHT+300_000, approved=False)


def audit(root, intervals=(GAP,), **kwargs):
    assert (Path(__file__).parents[2] / 'scripts/audit_classic_sampling_gaps.py').is_file()
    from scripts.audit_classic_sampling_gaps import audit_gaps
    return audit_gaps(root, intervals, **{**IDENTITY, **kwargs})


def write(root, at, **changes):
    raw = dict(totalWalletBalance='112233.44', totalMarginBalance='112234.44',
               totalUnrealizedProfit='1', availableBalance='90', assets=[dict(asset='USDT')])
    row = dict(schema_version=1, account_id=IDENTITY['account_id'], account_mode='classic',
               uid_sha256=IDENTITY['expected_uid_sha256'], credential_fingerprint='b'*64,
               identity_source='signed:GET /api/v3/account', source='signed:GET /fapi/v3/account',
               request_started_at_ms=at-100, observed_at_ms=at, timestamp_source='local_response_received',
               raw_snapshot=raw, raw_snapshot_sha256=_digest(raw), status='PENDING_VERIFICATION',
               shadow_only=True, financial_evidence_verified=False, snapshot_checks_passed=True,
               reasons=[], wallet_balance_usdt='112233.44', margin_balance_usdt='112234.44',
               unrealized_pnl_usdt='1', available_balance_usdt='90')
    row.update(changes)
    row['sample_id'] = _digest(row)
    day = datetime.fromtimestamp(at/1000, timezone.utc).date().isoformat()
    path = root / 'classic-observations' / day / f"{at}-{row['sample_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row))
    return path


def test_reads_only_strict_interior_across_utc_midnight(tmp_path, monkeypatch):
    second = dict(start_ms=MIDNIGHT+350_000, end_ms=MIDNIGHT+750_000, approved=True)
    for at in [GAP['start_ms'], GAP['end_ms'], MIDNIGHT+320_000, second['end_ms'], MIDNIGHT+86_400_000]:
        write(tmp_path, at)
    points = [write(tmp_path, MIDNIGHT-199_999), write(tmp_path, MIDNIGHT+50_001)]
    original_open = Path.open
    opened = []

    def tracked_open(path, mode='r', *args, **kwargs):
        assert mode in ('r', 'rb')
        opened.append(path)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', tracked_open)
    report = audit(tmp_path, [second, dict(GAP, account_id='private-name')])
    assert sorted(opened) == sorted(points)
    assert report['interval_count'] == 2
    assert report['approved_count'] == report['unapproved_count'] == 1
    assert report['valid_sample_count'] == 2
    assert report['invalid_sample_count'] == report['duplicate_count'] == 0
    assert report['max_remaining_seconds'] == 400
    assert report['intervals'] == [
        dict(GAP, valid_sample_count=2, invalid_sample_count=0, duplicate_count=0,
             max_remaining_seconds=250, v2_distinct_times=0, v2_max_local_spacing_seconds=500),
        dict(second, valid_sample_count=0, invalid_sample_count=0, duplicate_count=0,
             max_remaining_seconds=400, v2_distinct_times=0, v2_max_local_spacing_seconds=400)]
    assert report['shadow_only'] is True
    assert report['financial_evidence_verified'] is False
    encoded = json.dumps(report, allow_nan=False)
    for secret in [*IDENTITY.values(), 'b'*64, '112233.44', 'sample_id', 'raw_snapshot', '.json']:
        assert secret not in encoded


def test_rejects_mismatches_and_counts_distinct_times(tmp_path):
    at = MIDNIGHT
    write(tmp_path, at)
    write(tmp_path, at, request_started_at_ms=at-1)
    bad = [dict(account_id='other'), dict(uid_sha256='c'*64), dict(schema_version=True),
           dict(raw_snapshot_sha256='0'*64), dict(shadow_only=False), dict(margin_balance_usdt='999'),
           dict(observed_at_ms=at+100)]
    for i, changes in enumerate(bad, 1):
        write(tmp_path, at+i, **changes)
    write(tmp_path, at+20).write_text('{')
    path = write(tmp_path, at+21)
    path.rename(path.with_name(f"{at+21}-{'f'*64}.json"))
    path = write(tmp_path, at+22)
    path.write_text(path.read_text().replace('b'*64, 'a'*64))
    result = audit(tmp_path)
    for counts in [result, result['intervals'][0]]:
        assert counts['valid_sample_count'] == counts['duplicate_count'] == 1
        assert counts['invalid_sample_count'] == len(bad)+3
        assert counts['max_remaining_seconds'] == 300


def test_empty_spool_is_read_only_and_counts_leading_boundary(tmp_path):
    assert audit(tmp_path)['max_remaining_seconds'] == 500
    assert audit(tmp_path, [])['max_remaining_seconds'] is None
    assert not list(tmp_path.iterdir())
    write(tmp_path, MIDNIGHT+299_999)
    assert audit(tmp_path)['max_remaining_seconds'] == 499.999


@pytest.mark.parametrize('intervals,identity', [
    ([GAP, GAP], {}), ([dict(GAP, approved=1)], {}),
    ([dict(GAP, end_ms=GAP['start_ms'])], {}), ([GAP], dict(account_id=' ')),
    ([GAP], dict(expected_uid_sha256='x'*64)),
])
def test_rejects_ambiguous_inputs(tmp_path, intervals, identity):
    with pytest.raises(ValueError):
        audit(tmp_path, intervals, **identity)


def test_clock_spacing_kept_separate_even_with_same_millisecond_and_stdin_bundle(tmp_path):
    from ai_tuner.monitor.observation_clock import clock_fields
    import subprocess
    import sys
    at = MIDNIGHT
    write(tmp_path, at-100_000)
    write(tmp_path, at)
    write(tmp_path, at, **clock_fields((at-200, at-180, 800, 820, at-180), at-100, at, 900, 1000))
    write(tmp_path, at+100_000)
    result = audit(tmp_path)
    assert result['valid_sample_count'] == 3 and result['duplicate_count'] == 1
    assert result['max_remaining_seconds'] == 200
    assert result['v2_distinct_times'] == 1 and result['v2_max_local_spacing_seconds'] == 300
    assert result['intervals'][0]['v2_max_local_spacing_seconds'] == 300
    project = Path(__file__).parents[2]
    parts = [project/'ai_tuner/monitor/observation_clock.py',
             project/'scripts/risk_evidence_observation_report.py',
             project/'scripts/audit_classic_sampling_gaps.py']
    code = "\n".join(p.read_text().split("if __name__ == '__main__':")[0] for p in parts)
    code += f"\nprint(json.dumps(audit_gaps({str(tmp_path)!r}, {[GAP]!r}, **{IDENTITY!r})))"
    out = subprocess.check_output([sys.executable, '-I', '-'], input=code, cwd=tmp_path, text=True)
    assert json.loads(out) == result
    out = subprocess.check_output([sys.executable, '-I', str(parts[1]), '--state-dir', str(tmp_path),
        '--start-ms', str(GAP['start_ms']), '--end-ms', str(GAP['end_ms']), '--minimum-hours', '24'],
        cwd=tmp_path, text=True)
    report = json.loads(out)
    assert report['v1_sample_count'] == 3 and report['v2_sample_count'] == 1
    assert report['v2_max_local_spacing_seconds'] == 300 and not report['financial_evidence_verified']


@pytest.mark.parametrize('fault', ['none', 'events', 'missing', 'uid', 'wallet', 'coverage', 'duplicate',
                                   'receipt', 'clock_only', 'prior', 'malformed', 'raw', 'transfer'])
def test_endpoint_income_diagnostic_never_repairs_shadow_gap(tmp_path, fault):
    import hashlib
    start, end = GAP['start_ms'], GAP['end_ms']
    uid = IDENTITY['expected_uid_sha256']
    approval = dict(receipt_sha256='a'*64, revision=4)
    def point(at):
        raw = dict(totalWalletBalance='112233.44')
        amounts = dict(wallet_balance_usdt='112233.44', cumulative_income_usdt='0',
                       cumulative_net_transfer_usdt='0')
        obs = dict(as_of_ms=at, uid_sha256=uid, native_source='signed:GET /fapi/v1/income',
                   native_interval_start_ms=start+1, native_events=[], coverage_complete=True,
                   coverage_start_ms=start-1000, coverage_end_ms=at, single_asset_usdt=True,
                   raw_snapshot=raw, raw_snapshot_sha256=hashlib.sha256(
                       json.dumps(raw, separators=(',', ':')).encode()).hexdigest(), **amounts)
        return dict(account_mode='classic', account_id=IDENTITY['account_id'], policy_revision=4,
                    as_of_ms=at, financial_evidence_verified=True, acceptance_sha256='a'*64,
                    baseline=dict(exchange_time_ms=start-1000, equity_usd='112233.44', uid_sha256=uid),
                    observation=obs, **amounts)
    left, right = point(start), point(end)
    obs = right['observation']
    if fault == 'events': obs['native_events'] = [1]
    if fault == 'uid': obs['uid_sha256'] = 'f'*64
    if fault == 'wallet': obs['wallet_balance_usdt'] = '1'
    if fault == 'coverage': obs['native_interval_start_ms'] += 1
    if fault == 'receipt': right['acceptance_sha256'] = 'b'*64
    if fault == 'prior': left['financial_evidence_verified'] = False
    if fault == 'malformed': obs['cumulative_income_usdt'] = 'NaN'
    if fault == 'raw': obs['raw_snapshot_sha256'] = '0'*64
    if fault == 'transfer': right['cumulative_net_transfer_usdt'] = '1'
    if fault != 'missing': write(tmp_path, MIDNIGHT)
    if fault == 'duplicate': write(tmp_path, MIDNIGHT, credential_fingerprint='c'*64)
    if fault == 'clock_only': write(tmp_path, start+1)
    evidence = dict(approval, points={str(start):left, str(end):right})
    result = audit(tmp_path, income_evidence=evidence)
    assert result['intervals'][0]['empty_income_wallets_match'] is (fault == 'none')
    assert result['unapproved_count'] == 1 and not result['financial_evidence_verified']
    assert '112233' not in json.dumps(result)
