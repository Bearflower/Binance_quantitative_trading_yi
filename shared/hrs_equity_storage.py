"""Lossless HRS storage. Only the physical encoding changes, never the evidence hash."""
import hashlib
import json
import os


def storage_mode():
    mode = os.environ.get('HRS_EQUITY_STORAGE', 'legacy')
    if mode not in ('legacy', 'read', 'write'):
        raise ValueError('unknown HRS equity storage mode')
    return mode


def equity_payload_sql(alias=''):
    """Only project the decoded value. Keep WHERE, index expressions and ordering raw."""
    if alias not in ('', 'e'):
        raise ValueError('invalid equity alias')
    prefix = alias + '.' if alias else ''
    if storage_mode() == 'legacy':
        return prefix + 'payload'
    return (f'trading.hrs_expand_equity({prefix}account_id, {prefix}parts_sha256, '
            f'{prefix}payload) AS payload')


def split_equity(encoded):
    """One immutable dictionary per distinct historical context, not per sample."""
    doc = json.loads(encoded)
    gap = doc.get('history_gap_bounds')
    if (not isinstance(gap, dict) or gap.get('version') != 'hrs_conservative_gap_bounds_v1'
            or not isinstance(gap.get('receipts'), list) or not gap['receipts']
            or not isinstance(gap.get('bounds'), list) or not gap['bounds']
            or len(gap['bounds']) > 65536):
        return None
    dynamic = ('valuation_available_at', 'valuation_sha256')
    if not all(isinstance(gap.get(k), str) and gap[k] for k in dynamic):
        return None
    bounds = gap['bounds']
    if not all(isinstance(b, dict) and all(b.get(k) == gap[k] for k in dynamic) for b in bounds):
        return None
    for b in bounds:
        for k in dynamic:
            del b[k]
    root = {k: doc.pop(k) for k in ('historical_income_report', 'order_owners') if k in doc}
    parts = dict(version=1, root=root, receipts=gap.pop('receipts'), bounds=gap.pop('bounds'))
    def dump(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    text = dump(parts)
    if not 16384 <= len(text) <= 8 * 1024**2:
        return None
    return dump(doc), hashlib.sha256(text.encode()).hexdigest(), text


async def write_equity(connection, account, digest, segment, at, available, encoded, canonical):
    """Called under the existing account lock and transaction. Re-read before gate publication."""
    if not connection.is_in_transaction():
        raise RuntimeError('equity storage requires transaction')
    parts = split_equity(encoded)
    ref = None
    if parts:
        body, ref, text = parts
        await connection.execute('''INSERT INTO trading.hrs_equity_parts(account_id,parts_sha256,body)
            VALUES($1,$2,$3) ON CONFLICT(account_id,parts_sha256) DO NOTHING''', account, ref, text)
    else:
        body = encoded
    await connection.execute('''INSERT INTO trading.hrs_equity_evidence
        (account_id,evidence_sha256,segment_id,as_of,available_at,payload,parts_sha256)
        VALUES($1,$2,$3,$4,$5,$6::jsonb,$7) ON CONFLICT(account_id,evidence_sha256) DO NOTHING''',
        account, digest, segment, at, available, body, ref)
    row = await connection.fetchrow('''SELECT trading.hrs_expand_equity(account_id,parts_sha256,payload) AS payload
        FROM trading.hrs_equity_evidence WHERE account_id=$1 AND evidence_sha256=$2
        AND segment_id IS NOT DISTINCT FROM $3 AND as_of=$4 AND available_at=$5''',
        account, digest, segment, at, available)
    if not row:
        raise ValueError('equity envelope conflict')
    raw = row['payload']
    original = json.loads(raw) if isinstance(raw, str) else raw
    if canonical(original) != (encoded, digest):
        raise ValueError('equity storage roundtrip mismatch')
