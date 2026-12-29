"""Read-only shadow spacing inside supplied formal gaps. Never changes their status."""
from bisect import bisect_right
from datetime import datetime, timezone
import hashlib
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re

# A standalone stdin bundle may include the original validator verbatim.
if '_valid' not in globals():
    from scripts.risk_evidence_observation_report import _valid


_DAY_MS = 86_400_000


def _amount(value):
    if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]{1,32}(?:[.][0-9]{1,32})?', value):
        raise ValueError('invalid amount')
    return Decimal(value)


def _empty_income_wallet(left, right, start, end, account, uid, approval):
    """Only corroborate a native empty income interval. Never infer intragap equity."""
    def point(row, stamp):
        o, base = row['observation'], row['baseline']
        raw = o['raw_snapshot']
        digest = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if not (row['account_id'] == account and row['account_mode'] == 'classic'
                and row['financial_evidence_verified'] is True and o['single_asset_usdt'] is True
                and type(row['policy_revision']) is int and row['policy_revision'] == approval['revision']
                and row['acceptance_sha256'] == approval['receipt_sha256']
                and re.fullmatch('[0-9a-f]{64}', row['acceptance_sha256'])
                and o['uid_sha256'] == base['uid_sha256'] == uid and digest == o['raw_snapshot_sha256']
                and type(base['exchange_time_ms']) is int and 0 < base['exchange_time_ms'] <= stamp
                and o['coverage_start_ms'] == base['exchange_time_ms']
                and o['coverage_complete'] is True and o['native_source'] == 'signed:GET /fapi/v1/income'
                and o['coverage_end_ms'] == row['as_of_ms'] == o['as_of_ms'] == stamp):
            raise ValueError('endpoint identity')
        fields = ('wallet_balance_usdt', 'cumulative_income_usdt', 'cumulative_net_transfer_usdt')
        sums = tuple(_amount(o[k]) for k in fields)
        if (sums != tuple(_amount(row[k]) for k in fields)
                or sums[0] != _amount(raw['totalWalletBalance'])
                or sums[0] != _amount(base['equity_usd']) + sums[1] + sums[2]):
            raise ValueError('endpoint balance')
        return sums

    try:
        with localcontext() as ctx:
            ctx.prec = 80
            first = point(left, start)
            obs = right['observation']
            if (point(right, end) == first and left['baseline'] == right['baseline']
                    and obs['native_interval_start_ms'] == start + 1 and obs['native_events'] == []):
                return first[0]
    except (TypeError, KeyError, ValueError, ArithmeticError, RecursionError):
        pass
    return None


def _matching_version(path, at, account_id, expected_uid_sha256, check=None):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        row = json.loads(path.read_text(encoding='utf-8'))
        if (_valid(row) and type(row['schema_version']) is int
                and row['account_id'] == account_id and row['uid_sha256'] == expected_uid_sha256
                and row['observed_at_ms'] == at and path.name == f"{at}-{row['sample_id']}.json"):
            if check is not None:
                check(row)
            return row['schema_version']
        return False
    except (OSError, ValueError, RecursionError):
        return False


def audit_gaps(state_dir, intervals, *, account_id, expected_uid_sha256, income_evidence=None):
    """Inspect disjoint open intervals, counting a valid instant once even on retries.

    Only files with a timestamp prefix in the requested intervals can be attributed.
    Spacing includes the two supplied endpoints, which are never shadow samples.
    """
    if (not isinstance(account_id, str) or not account_id.strip()
            or not isinstance(expected_uid_sha256, str)
            or not re.fullmatch('[0-9a-f]{64}', expected_uid_sha256)):
        raise ValueError('invalid identity binding')
    gaps = []
    days = set()
    for item in intervals:
        if (not isinstance(item, dict) or type(item.get('start_ms')) is not int
                or type(item.get('end_ms')) is not int or type(item.get('approved')) is not bool
                or not 0 <= item['start_ms'] < item['end_ms']):
            raise ValueError('invalid interval')
        start, end = item['start_ms'], item['end_ms']
        days.update(range((start+1)//_DAY_MS, (end-1)//_DAY_MS+1))
        gaps.append(dict(start_ms=start, end_ms=end, approved=item['approved'],
                         invalid_sample_count=0, duplicate_count=0))
    gaps.sort(key=lambda gap: gap['start_ms'])
    starts = [gap['start_ms'] for gap in gaps]
    if any(left['end_ms'] > right for left, right in zip(gaps, starts[1:])):
        raise ValueError('overlapping intervals')

    root = Path(state_dir) / 'classic-observations'
    times = [set() for gap in gaps]
    clock_times = [set() for gap in gaps]
    wallets = []
    if income_evidence is not None:
        points = income_evidence['points']
        for gap in gaps:
            start, end = gap['start_ms'], gap['end_ms']
            wallets.append(_empty_income_wallet(points.get(str(start)), points.get(str(end)),
                                                 start, end, account_id, expected_uid_sha256, income_evidence))
            gap['empty_income_endpoints_match'] = wallets[-1] is not None
            gap['matching_wallet_count'] = 0
    for day in sorted(days):
        directory = root / datetime.fromtimestamp(day*86400, timezone.utc).date().isoformat()
        if root.is_symlink() or directory.is_symlink():
            raise ValueError('symlinked observation directory')
        try:
            for path in directory.iterdir():
                match = re.fullmatch(r'([0-9]+)(?:-.*)?\.json', path.name)
                if not match:
                    continue
                at = int(match[1])
                index = bisect_right(starts, at)-1
                if index < 0 or not starts[index] < at < gaps[index]['end_ms']:
                    continue
                gap = gaps[index]
                def check(row):
                    if (row['request_started_at_ms'] > gap['start_ms']
                            and wallets[index] == _amount(row['wallet_balance_usdt'])):
                        gap['matching_wallet_count'] += 1
                version = at//_DAY_MS == day and _matching_version(
                    path, at, account_id, expected_uid_sha256, check if income_evidence is not None else None)
                if not version:
                    gap['invalid_sample_count'] += 1
                    continue
                if version == 2:
                    clock_times[index].add(at)
                if at in times[index]:
                    gap['duplicate_count'] += 1
                else:
                    times[index].add(at)
        except FileNotFoundError:
            continue

    for gap, seen, timed in zip(gaps, times, clock_times):
        gap['v2_distinct_times'] = len(timed)
        edges = [gap['start_ms'], *sorted(timed), gap['end_ms']]
        gap['v2_max_local_spacing_seconds'] = max(b-a for a, b in zip(edges, edges[1:]))/1000
        gap['valid_sample_count'] = len(seen)
        if income_evidence is not None:
            gap['empty_income_wallets_match'] = (0 < len(seen) == gap['matching_wallet_count']
                and not gap['invalid_sample_count'] and not gap['duplicate_count'])
        bounds = [gap['start_ms'], *sorted(seen), gap['end_ms']]
        gap['max_remaining_seconds'] = max(b-a for a, b in zip(bounds, bounds[1:]))/1000
    approved = sum(gap['approved'] for gap in gaps)
    return dict(scope='shadow_sampling_only', shadow_only=True, financial_evidence_verified=False,
                interval_count=len(gaps), approved_count=approved, unapproved_count=len(gaps)-approved,
                valid_sample_count=sum(g['valid_sample_count'] for g in gaps),
                invalid_sample_count=sum(g['invalid_sample_count'] for g in gaps),
                duplicate_count=sum(g['duplicate_count'] for g in gaps),
                max_remaining_seconds=max((g['max_remaining_seconds'] for g in gaps), default=None),
                v2_distinct_times=sum(len(seen) for seen in clock_times),
                v2_max_local_spacing_seconds=max((g['v2_max_local_spacing_seconds'] for g in gaps), default=None),
                intervals=gaps)
