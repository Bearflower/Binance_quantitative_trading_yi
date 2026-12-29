#!/usr/bin/env python3
"""Read-only local shadow sampling acceptance, NOT financial/risk acceptance.

Hashes establish file integrity, not exchange signatures. risk-health is sparse
failure/event telemetry: it cannot establish attribution availability percentiles
or a successful 48-hour financial acceptance. No network or database access.
"""
import argparse
from collections import Counter
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import time


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


# A standalone stdin bundle can prepend the same pure verifier verbatim.
if 'valid_clock' not in globals():
    def valid_clock(row):
        from ai_tuner.monitor.observation_clock import valid_clock as verify
        return verify(row)


def _valid(row):
    try:
        if not isinstance(row, dict):
            return False
        version = row['schema_version']
        if type(version) is not int or version not in (1, 2):
            return False
        if version == 1 and ('clock_bounds' in row or 'clock_evidence' in row):
            return False
        if version == 2 and not valid_clock(row):
            return False
        if (row['account_mode'] != 'classic'
                or not isinstance(row['account_id'], str) or not row['account_id'].strip()
                or row['status'] != 'PENDING_VERIFICATION' or row['shadow_only'] is not True
                or row['financial_evidence_verified'] is not False
                or row['snapshot_checks_passed'] is not True or row['reasons'] != []
                or row['source'] != 'signed:GET /fapi/v3/account'
                or row['identity_source'] != 'signed:GET /api/v3/account'
                or row['timestamp_source'] != 'local_response_received'):
            return False
        for key in ('uid_sha256', 'credential_fingerprint'):
            if (not isinstance(row[key], str) or len(row[key]) != 64
                    or any(c not in '0123456789abcdef' for c in row[key])):
                return False
        started, observed = row['request_started_at_ms'], row['observed_at_ms']
        if type(started) is not int or type(observed) is not int or not 0 <= observed-started <= 120000:
            return False
        raw = row['raw_snapshot']
        if row['raw_snapshot_sha256'] != _digest(raw):
            return False
        if row['sample_id'] != _digest({k:v for k,v in row.items() if k != 'sample_id'}):
            return False
        fields = [('totalWalletBalance', 'wallet_balance_usdt'),
                  ('totalMarginBalance', 'margin_balance_usdt'),
                  ('totalUnrealizedProfit', 'unrealized_pnl_usdt'),
                  ('availableBalance', 'available_balance_usdt')]
        values = []
        for source, normalized in fields:
            value = Decimal(str(raw[source]))
            if not value.is_finite() or value != Decimal(str(row[normalized])):
                return False
            values.append(value)
        if values[0] + values[2] != values[1]:
            return False
        assets = raw['assets']
        if not isinstance(assets, list) or not assets:
            return False
        for asset in assets:
            if asset['asset'] != 'USDT' and (Decimal(str(asset.get('walletBalance', 0))) != 0
                    or Decimal(str(asset.get('unrealizedProfit', 0))) != 0):
                return False
        return True
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


def _reject_nonfinite(value):
    raise ValueError('nonfinite_json_number')


def _read(path):
    try:
        return json.loads(path.read_text(), parse_constant=_reject_nonfinite), None
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__


def build_report(state_dir, *, start_ms, end_ms, minimum_hours, now_ms=None):
    """Inclusive observation bounds; deterministic with an injected wall clock."""
    if (type(start_ms) is not int or type(end_ms) is not int or start_ms >= end_ms
            or minimum_hours not in (24, 48)):
        raise ValueError('require ordered integer bounds and minimum_hours 24 or 48')
    now_ms = int(time.time()*1000) if now_ms is None else now_ms
    root = Path(state_dir)
    rows, invalid, seen, duplicates = [], [], set(), 0
    for path in sorted((root / 'classic-observations').glob('**/*.json')):
        row, error = _read(path)
        at = row.get('observed_at_ms') if isinstance(row, dict) else None
        if type(at) is int and not start_ms <= at <= end_ms:
            continue
        if error or not _valid(row):
            invalid.append(dict(file=str(path.relative_to(root)), reason=error or 'invalid_observation'))
            continue
        if row['sample_id'] in seen:
            duplicates += 1
            continue
        seen.add(row['sample_id'])
        rows.append(row)
    rows.sort(key=lambda r: (r['observed_at_ms'], r['sample_id']))
    identities = sorted({(r['account_id'], r['uid_sha256']) for r in rows})
    times = sorted({r['observed_at_ms'] for r in rows})
    v2 = [r['observed_at_ms'] for r in rows if r['schema_version'] == 2]
    v2_edges = [start_ms, *v2, end_ms]
    v2_spacing = max(b-a for a, b in zip(v2_edges, v2_edges[1:]))/1000
    intervals = []
    boundaries = [start_ms] + times + [end_ms]
    for index, (left, right) in enumerate(zip(boundaries, boundaries[1:])):
        kind = ('whole_window' if not times else 'start_boundary' if index == 0
                else 'end_boundary' if index == len(boundaries)-2 else 'observed_spacing')
        intervals.append(dict(start_ms=left, end_ms=right, seconds=(right-left)/1000, kind=kind))
    spacings = sorted(i['seconds'] for i in intervals)
    # Nearest-rank P99, including unobserved leading/trailing coverage.
    p99 = spacings[math.ceil(len(spacings)*.99)-1]
    observed_spacings = sorted((right-left)/1000 for left, right in zip(times, times[1:]))
    observed_p99 = (observed_spacings[math.ceil(len(observed_spacings)*.99)-1]
                    if observed_spacings else None)
    gaps = [i for i in intervals if i['seconds'] > 300]
    health, health_errors = [], []
    health_paths = list((root / 'risk-health').glob('**/*.json'))
    observation_health_paths = list((root / 'classic-observation-health').glob('**/*.json'))
    health_paths += observation_health_paths
    latest = root / 'classic-observation-health.json'
    if latest.exists():
        health_paths.append(latest)
    health_seen = set()
    for path in sorted(health_paths):
        row, error = _read(path)
        at = row.get('observed_ms') if isinstance(row, dict) else None
        if error or type(at) is not int:
            health_errors.append(str(path.relative_to(root)))
        elif start_ms <= at <= end_ms:
            key = _digest(row)
            if key not in health_seen:
                health_seen.add(key)
                health.append(row)
    transport = [r for r in health if r.get('collection_error_code') or any(
        term in json.dumps(r.get('reasons', []), ensure_ascii=False).lower()
        for term in ('timeout', 'connectionerror', 'aiohttp', 'clienterror'))]
    span = times[-1]-times[0] if len(times) >= 2 else 0
    insufficient, failures = [], []
    if end_ms-start_ms < minimum_hours*3600000:
        insufficient.append('requested_window_too_short')
    if end_ms > now_ms:
        insufficient.append('window_not_elapsed')
    if span < minimum_hours*3600000:
        insufficient.append('observed_span_too_short')
    if invalid:
        failures.append('invalid_observations')
    if len(identities) > 1:
        failures.append('mixed_account_identity')
    if health_errors:
        failures.append('unreadable_health_records')
    # Empty/future windows are insufficient, not evidence of future failures.
    if times and end_ms <= now_ms:
        if gaps:
            failures.append('sampling_gap_over_300_seconds')
        if p99 >= 120:
            failures.append('sampling_p99_not_below_120_seconds')
    return dict(schema_version=1, scope='raw_classic_observation_sampling_only',
        status='fail' if failures else 'insufficient' if insufficient else 'pass',
        start_ms=start_ms, end_ms=end_ms, generated_at_ms=now_ms, minimum_hours=minimum_hours,
        requested_duration_hours=(end_ms-start_ms)/3600000, observed_span_hours=span/3600000,
        v1_sample_count=len(rows)-len(v2), v2_sample_count=len(v2),
        v2_max_local_spacing_seconds=v2_spacing,
        first_observed_ms=times[0] if times else None, last_observed_ms=times[-1] if times else None,
        valid_sample_count=len(rows), distinct_observation_times=len(times), duplicate_count=duplicates,
        invalid_sample_count=len(invalid), invalid_samples=invalid, account_identities=identities,
        intervals=dict(count=len(intervals), p99_seconds=p99, observed_p99_seconds=observed_p99,
                       maximum_seconds=max(spacings),
                       percentile_method='nearest_rank_including_boundaries'),
        gaps_over_300_seconds=gaps, failure_reasons=failures, insufficient_reasons=insufficient,
        financial_evidence_verified=False, timestamp_comparison='no_cross_timestamp_balance_equality_claim',
        risk_health=dict(record_count=len(health), transport_failure_count=len(transport),
            transport_failures=transport, statuses=dict(Counter(r.get('status', 'UNKNOWN') for r in health)),
            records=health, unreadable_records=health_errors, complete_success_telemetry=False),
        limitations=['raw_facts_pending_financial_verification',
                     'sparse_risk_health_cannot_prove_attribution_availability'] +
                    ([] if observation_health_paths else
                     ['latest_only_observation_health_may_omit_prior_failures']))


def main():
    # Direct execution outside the project must load the same stdlib-only verifier.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--start-ms', type=int, required=True)
    parser.add_argument('--end-ms', type=int, required=True)
    parser.add_argument('--minimum-hours', type=int, choices=(24, 48), required=True)
    args = parser.parse_args()
    try:
        report = build_report(args.state_dir, start_ms=args.start_ms, end_ms=args.end_ms,
                              minimum_hours=args.minimum_hours)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
