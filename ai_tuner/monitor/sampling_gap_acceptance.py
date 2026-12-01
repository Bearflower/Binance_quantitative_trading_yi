"""Exact administrator-reviewed sampling exceptions, independent of history scope."""
from datetime import datetime


def sampling_exceptions(policy):
    raw = policy.payload.get('classic_sampling_gap_exceptions', [])
    if not isinstance(raw, list):
        raise ValueError('sampling_exception_scope_invalid')
    if not raw:
        return ()
    effective = datetime.fromisoformat(policy.payload['effective_at'])
    if effective.tzinfo is None:
        raise ValueError('sampling_exception_clock_invalid')
    boundary = int(policy.accepted_through.timestamp() * 1000)
    cutoff = int(effective.timestamp() * 1000)
    result = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {'start_ms', 'end_ms'}:
            raise ValueError('sampling_exception_scope_invalid')
        left, right = item['start_ms'], item['end_ms']
        if (type(left) is not int or type(right) is not int
                or left < boundary or right - left <= 300000 or right > cutoff
                or result and left < result[-1][1]):
            raise ValueError('sampling_exception_scope_invalid')
        result.append((left, right))
    return tuple(result)


async def verify_sampling_exception_sources(conn, policy, previous):
    approved = sampling_exceptions(policy)
    if not approved:
        return
    if previous is None:
        raise ValueError('sampling_exception_parent_missing')
    mutable = {'revision', 'effective_at', 'approval_ref', 'classic_sampling_gap_exceptions'}
    before = {k: v for k, v in previous.payload.items() if k not in mutable}
    after = {k: v for k, v in policy.payload.items() if k not in mutable}
    if before != after:
        raise ValueError('sampling_exception_changed_other_approval_scope')
    rows = await conn.fetch('''WITH points AS (
        SELECT sample_time_ms,
               lag(sample_time_ms,1,$2::bigint) OVER (ORDER BY sample_time_ms) AS prev
        FROM trading.classic_account_risk_point
        WHERE account_id=$1 AND sample_time_ms>$2
      ) SELECT prev,sample_time_ms FROM points
        WHERE sample_time_ms-prev>300000 ORDER BY sample_time_ms''',
        policy.account_id, int(policy.accepted_through.timestamp() * 1000))
    actual = tuple((r['prev'], r['sample_time_ms']) for r in rows)
    if actual != approved:
        raise ValueError('sampling_exception_source_mismatch_or_additional_gap')
