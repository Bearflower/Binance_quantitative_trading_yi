"""Append-only raw algo-history capture, deliberately NOT a reusable cache.

An allAlgoOrders creation-time window can contain live orders whose actual order
ID appears later. Terminal returned rows (or an empty list) do not establish that
all relevant orders were observed. Until those exchange semantics are proven,
these records never grant coverage, cache reuse, or attribution cursor progress.
Local hashes detect corruption; they are not exchange cryptographic signatures.
No network, database, scheduler integration or policy mutation occurs here.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

_IDENTITY_KEYS = frozenset(('account_id', 'uid_sha256', 'account_mode', 'endpoint',
                            'parser_version', 'symbol', 'start_ms', 'end_ms'))


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError('attribution_window_noncanonical_payload') from exc


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _identity(identity):
    if not isinstance(identity, dict) or set(identity) != _IDENTITY_KEYS:
        raise ValueError('attribution_window_identity_fields')
    for key in ('account_id', 'parser_version'):
        if not isinstance(identity[key], str) or not identity[key].strip():
            raise ValueError('attribution_window_identity_' + key)
    if (not isinstance(identity['uid_sha256'], str)
            or re.fullmatch('[0-9a-f]{64}', identity['uid_sha256']) is None):
        raise ValueError('attribution_window_identity_uid')
    if identity['account_mode'] not in ('classic', 'pm'):
        raise ValueError('attribution_window_identity_mode')
    if identity['endpoint'] not in ('/fapi/v1/allAlgoOrders', '/papi/v1/um/algo/allAlgoOrders'):
        raise ValueError('attribution_window_identity_endpoint')
    if (not isinstance(identity['symbol'], str)
            or re.fullmatch('[A-Z0-9_]{1,40}', identity['symbol']) is None):
        raise ValueError('attribution_window_identity_symbol')
    left, right = identity['start_ms'], identity['end_ms']
    if type(left) is not int or type(right) is not int or not 0 <= left < right:
        raise ValueError('attribution_window_identity_bounds')
    return dict(identity)


def _record(identity, rows, observed_at_ms, source_claimed_complete):
    identity = _identity(identity)
    if type(observed_at_ms) is not int or observed_at_ms < identity['end_ms']:
        raise ValueError('attribution_window_observed_time')
    if type(source_claimed_complete) is not bool:
        raise ValueError('attribution_window_completeness_type')
    if not isinstance(rows, list) or any(not isinstance(row, dict)
            or row.get('symbol') != identity['symbol'] for row in rows):
        raise ValueError('attribution_window_rows_or_symbol')
    # Round-trip takes a detached copy; retain all nonterminal/no-actual-ID rows.
    rows = json.loads(_canonical(rows))
    record = dict(schema_version=1, identity=identity, raw_rows=rows, row_count=len(rows),
        observed_at_ms=observed_at_ms, raw_rows_sha256=_digest(rows),
        source_claimed_complete=source_claimed_complete, possibly_truncated=len(rows) >= 1000,
        coverage_verified=False, cache_reusable=False, shadow_only=True,
        reuse_block_reason='algo_history_window_semantics_unproven')
    record['record_id'] = _digest(record)
    return record


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class AttributionWindowStore:
    """Filesystem receipts only; read never suppresses any future API request.

    commit is synchronous with no await/cancellation boundary. A caller cancelled
    before commit publishes nothing; once called, a full record is atomically
    published or an exception is raised. No cursor exists to advance on failure.
    Repeated identical receipts are idempotent; later observations append.
    """
    def __init__(self, state_dir):
        self.root = Path(state_dir) / 'attribution-windows'

    def commit(self, identity, rows, *, observed_at_ms, source_claimed_complete=False):
        record = _record(identity, rows, observed_at_ms, source_claimed_complete)
        directory = self.root / _digest(record['identity'])
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _sync_directory(self.root.parent)
        _sync_directory(self.root)
        target = directory / (record['record_id'] + '.json')
        encoded = _canonical(record)
        with tempfile.NamedTemporaryFile(dir=directory, prefix='.pending-') as temporary:
            temporary.write(encoded)
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, target)
            except FileExistsError:
                if target.read_bytes() != encoded:
                    raise ValueError('attribution_window_existing_integrity_conflict')
            _sync_directory(directory)
        return target

    def read(self, identity):
        identity = _identity(identity)
        directory = self.root / _digest(identity)
        records = []
        for path in sorted(directory.glob('*.json')):
            try:
                record = json.loads(path.read_bytes())
                expected = _record(record['identity'], record['raw_rows'], record['observed_at_ms'],
                                   record['source_claimed_complete'])
                if (_canonical(record) != _canonical(expected) or record['identity'] != identity
                        or path.name != expected['record_id'] + '.json'):
                    raise ValueError('record mismatch')
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError('attribution_window_integrity_error:' + path.name) from exc
            records.append(record)
        return sorted(records, key=lambda row: (row['observed_at_ms'], row['record_id']))
