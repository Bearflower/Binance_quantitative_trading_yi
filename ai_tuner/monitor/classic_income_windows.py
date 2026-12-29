"""Phase-two shadow native income receipts; no live consumer or DB mutation.

Bounds are inclusive, matching native_income_window. A complete receipt means
that existing authenticated all-type pagination completed for these bounds at
this observation time; it is not ownership/risk approval or a promise that the
exchange cannot publish delayed events later. Transfers are never filtered.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from ai_tuner.monitor.classic_account_risk import (
    native_income_window, number, ECONOMIC_TYPES, TRANSFER_TYPES,
)
from shared.accounting.equity_bridge import signed_spot_uid_sha256
from shared.binance_account_mode import verify_trading_mode
from shared.readonly_client import ReadOnlyBinanceClient

_SOURCE = 'signed:GET /fapi/v1/income'
_VERSION = 'native_income_window_v1'
# Same conservative eligibility bound as collect_classic_risk's native fetch.
_NATIVE_RETENTION_MS = 89 * 86400000
_SAFE_ERRORS = frozenset(('classic_income_page_invalid', 'classic_income_identity_invalid',
    'classic_cashflow_type_unclassified', 'classic_income_duplicate_or_pagination_overlap',
    'classic_income_page_budget_exhausted', 'nonfinite_classic_risk_value',
    'classic_account_identity_mismatch', 'classic_income_request_time_invalid',
    'classic_income_retention_gap'))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _binding(account_id, uid):
    if (not isinstance(account_id, str) or not account_id.strip()
            or not isinstance(uid, str) or len(uid) != 64
            or any(c not in '0123456789abcdef' for c in uid)):
        raise ValueError('classic_income_identity_binding_invalid')
    return dict(account_id=account_id, uid_sha256=uid, account_mode='classic',
                source=_SOURCE, parser_version=_VERSION)


def _bounds(start, end):
    if type(start) is not int or type(end) is not int or not 0 <= start <= end:
        raise ValueError('classic_income_window_bounds_invalid')


def _rows(rows, start, end):
    if not isinstance(rows, list):
        raise ValueError('classic_income_rows_invalid')
    seen = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get('time')) is not int
                or not start <= row['time'] <= end or row.get('tranId') is None
                or not isinstance(row.get('incomeType'), str)):
            raise ValueError('classic_income_identity_invalid')
        amount = number(row.get('income'))
        if amount and (row.get('asset') != 'USDT'
                or row['incomeType'] not in ECONOMIC_TYPES | TRANSFER_TYPES):
            raise ValueError('classic_cashflow_type_unclassified')
        key = (row['incomeType'], str(row['tranId']))
        if key in seen:
            raise ValueError('classic_income_duplicate_or_pagination_overlap')
        seen[key] = _canonical(row)
    return seen


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _commit(state_dir, record):
    root = Path(state_dir) / 'classic-income-windows'
    directory = root / _digest(record['binding'])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _sync_directory(root.parent)
    _sync_directory(root)
    target = directory / (record['window_id'] + '.json')
    encoded = _canonical(record)
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.pending-') as temporary:
        temporary.write(encoded)
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, target)
        except FileExistsError:
            if target.read_bytes() != encoded:
                raise ValueError('classic_income_existing_integrity_conflict')
        _sync_directory(directory)
    return target


async def capture_income_window(client, state_dir, *, account_id, expected_uid_sha256,
                                start_ms, end_ms, clock=time.time):
    """Publish only after identity, mode and every native income page succeed.

    Cancellation before complete fetch publishes nothing. Publication itself has
    no await boundary. No native collector cursor or financial state is changed.
    """
    binding = _binding(account_id, expected_uid_sha256)
    _bounds(start_ms, end_ms)
    if (not isinstance(client, ReadOnlyBinanceClient) or client.use_unified_account
            or client.testnet or client.base_url.rstrip('/') != 'https://fapi.binance.com'):
        raise ValueError('classic_readonly_production_client_required')
    try:
        await verify_trading_mode(client, require_can_trade=False)
        uid = await signed_spot_uid_sha256(client, require_classic_read=True)
        if uid != expected_uid_sha256:
            raise ValueError('classic_account_identity_mismatch')
        started = int(clock()*1000)
        if end_ms > started:
            raise ValueError('classic_income_request_time_invalid')
        if started - start_ms > _NATIVE_RETENTION_MS:
            raise ValueError('classic_income_retention_gap')
        rows = await native_income_window(client, start_ms, end_ms)
        observed = int(clock()*1000)
        if observed < started:
            raise ValueError('classic_income_request_time_invalid')
        _rows(rows, start_ms, end_ms)
        record = dict(schema_version=1, binding=binding, coverage_start_ms=start_ms,
            coverage_end_ms=end_ms, bounds='inclusive', request_started_at_ms=started,
            observed_at_ms=observed, timestamp_source='local_response_received',
            raw_rows=rows, raw_rows_sha256=_digest(rows), native_coverage_complete=True,
            shadow_only=True, financial_evidence_verified=False)
        record['window_id'] = _digest(record)
        return _commit(state_dir, record)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in _SAFE_ERRORS else (
            'classic_income_capture_failed:' + type(exc).__name__)
        raise ValueError(reason) from None


def _read_record(path, binding):
    try:
        record = json.loads(path.read_bytes())
        body = {key:value for key,value in record.items() if key != 'window_id'}
        if (record['window_id'] != _digest(body) or path.name != record['window_id']+'.json'
                or _canonical(record['binding']) != _canonical(binding)
                or type(record['schema_version']) is not int or record['schema_version'] != 1
                or record['bounds'] != 'inclusive' or record['native_coverage_complete'] is not True
                or record['shadow_only'] is not True or record['financial_evidence_verified'] is not False
                or record['timestamp_source'] != 'local_response_received'):
            raise ValueError('integrity')
        left, right = record['coverage_start_ms'], record['coverage_end_ms']
        _bounds(left, right)
        started, observed = record['request_started_at_ms'], record['observed_at_ms']
        if type(started) is not int or type(observed) is not int or not right <= started <= observed:
            raise ValueError('time')
        # Validate eligibility when fetched, not at today's date: an immutable
        # receipt captured in range remains evidence after native retention lapses.
        if started - left > _NATIVE_RETENTION_MS:
            raise ValueError('classic_income_retention_gap')
        _rows(record['raw_rows'], left, right)
        if record['raw_rows_sha256'] != _digest(record['raw_rows']):
            raise ValueError('rows digest')
        return record
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise ValueError('classic_income_window_integrity_invalid') from None


def read_contiguous_income(state_dir, *, account_id, uid_sha256, start_ms, end_ms):
    """Return only requested coverage; reject gaps and inconsistent overlaps.

    Overlap comparisons include missing rows, not just differing duplicate IDs.
    Receipts are observations, not a cache TTL or permission to skip fresh fetches.
    """
    binding = _binding(account_id, uid_sha256)
    _bounds(start_ms, end_ms)
    directory = Path(state_dir) / 'classic-income-windows' / _digest(binding)
    records = [_read_record(path, binding) for path in sorted(directory.glob('*.json'))]
    records = [r for r in records if r['coverage_start_ms'] <= end_ms and r['coverage_end_ms'] >= start_ms]
    records.sort(key=lambda r: (r['coverage_start_ms'], r['coverage_end_ms'], r['window_id']))
    for index, left in enumerate(records):
        for right in records[index+1:]:
            lower = max(left['coverage_start_ms'], right['coverage_start_ms'])
            upper = min(left['coverage_end_ms'], right['coverage_end_ms'])
            if lower > upper:
                continue
            def overlap(record):
                return {(row['incomeType'], str(row['tranId'])):_canonical(row)
                        for row in record['raw_rows'] if lower <= row['time'] <= upper}
            if overlap(left) != overlap(right):
                raise ValueError('classic_income_overlap_conflict')
    frontier, seen, rows = start_ms, {}, []
    for record in records:
        if record['coverage_start_ms'] > frontier:
            raise ValueError('classic_income_coverage_gap')
        frontier = max(frontier, record['coverage_end_ms']+1)
        for row in record['raw_rows']:
            key = (row['incomeType'], str(row['tranId']))
            if key in seen and seen[key] != _canonical(row):
                raise ValueError('classic_income_duplicate_conflict')
            if key not in seen and start_ms <= row['time'] <= end_ms:
                rows.append(row)
            seen[key] = _canonical(row)
    if frontier <= end_ms:
        raise ValueError('classic_income_coverage_gap')
    return dict(binding=binding, coverage_start_ms=start_ms, coverage_end_ms=end_ms,
        bounds='inclusive', native_coverage_complete=True, financial_evidence_verified=False,
        shadow_only=True, raw_rows=sorted(rows, key=lambda r:(r['time'], r['incomeType'], str(r['tranId']))),
        window_ids=[r['window_id'] for r in records])
