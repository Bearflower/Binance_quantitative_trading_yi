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
             max_remaining_seconds=250),
        dict(second, valid_sample_count=0, invalid_sample_count=0, duplicate_count=0,
             max_remaining_seconds=400)]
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
