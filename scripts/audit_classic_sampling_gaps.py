"""Read-only shadow spacing inside supplied formal gaps. Never changes their status."""
from bisect import bisect_right
from datetime import datetime, timezone
import json
from pathlib import Path
import re

# A standalone stdin bundle may include the original validator verbatim.
if '_valid' not in globals():
    from scripts.risk_evidence_observation_report import _valid


_DAY_MS = 86_400_000


def _matches(path, at, account_id, expected_uid_sha256):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        row = json.loads(path.read_text(encoding='utf-8'))
        return (_valid(row) and type(row['schema_version']) is int
                and row['account_id'] == account_id and row['uid_sha256'] == expected_uid_sha256
                and row['observed_at_ms'] == at and path.name == f"{at}-{row['sample_id']}.json")
    except (OSError, ValueError, RecursionError):
        return False


def audit_gaps(state_dir, intervals, *, account_id, expected_uid_sha256):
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
                if at//_DAY_MS != day or not _matches(path, at, account_id, expected_uid_sha256):
                    gap['invalid_sample_count'] += 1
                elif at in times[index]:
                    gap['duplicate_count'] += 1
                else:
                    times[index].add(at)
        except FileNotFoundError:
            continue

    for gap, seen in zip(gaps, times):
        gap['valid_sample_count'] = len(seen)
        bounds = [gap['start_ms'], *sorted(seen), gap['end_ms']]
        gap['max_remaining_seconds'] = max(b-a for a, b in zip(bounds, bounds[1:]))/1000
    approved = sum(gap['approved'] for gap in gaps)
    return dict(scope='shadow_sampling_only', shadow_only=True, financial_evidence_verified=False,
                interval_count=len(gaps), approved_count=approved, unapproved_count=len(gaps)-approved,
                valid_sample_count=sum(g['valid_sample_count'] for g in gaps),
                invalid_sample_count=sum(g['invalid_sample_count'] for g in gaps),
                duplicate_count=sum(g['duplicate_count'] for g in gaps),
                max_remaining_seconds=max((g['max_remaining_seconds'] for g in gaps), default=None),
                intervals=gaps)
