"""Independent, append-only classic account facts for shadow comparison.

This spool never writes risk points, income watermarks, baselines or READY state.
A signed HTTP request authenticates the source; the content hash below is an
integrity/idempotency key, not an exchange cryptographic signature. Local receipt
of the response is recorded explicitly, not presented as exchange event time.
"""
from __future__ import annotations

from shared import evidence_tap as tap
import fcntl
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from ai_tuner.monitor.observation_clock import clock_fields
from shared.accounting.equity_bridge import signed_spot_uid_sha256
from shared.binance_account_mode import verify_trading_mode
from shared.readonly_client import ReadOnlyBinanceClient


def _mono_ms():
    return time.monotonic_ns()//1_000_000


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append_classic_observation(state_dir, record):
    """Publish a complete immutable record; replay of the same record is a no-op."""
    body = {key: value for key, value in record.items() if key != 'sample_id'}
    digest = _digest(body)
    if record.get('sample_id') != digest:
        raise ValueError('classic_observation_digest_mismatch')
    if (record.get('status') != 'PENDING_VERIFICATION' or record.get('shadow_only') is not True
            or record.get('financial_evidence_verified') is not False):
        raise ValueError('classic_observation_pending_only')
    day = datetime.fromtimestamp(record['observed_at_ms']/1000, timezone.utc).date().isoformat()
    root = Path(state_dir) / 'classic-observations'
    directory = root / day
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _sync_directory(root.parent)
    _sync_directory(root)
    target = directory / f"{record['observed_at_ms']}-{digest}.json"
    encoded = _canonical(record)
    # Link publishes atomically without replace; fsync covers data and directory.
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.pending-') as temporary:
        temporary.write(encoded)
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, target)
        except FileExistsError:
            if target.read_bytes() != encoded:
                raise ValueError('classic_observation_existing_digest_conflict')
        _sync_directory(directory)
    return target


def _snapshot_checks(snapshot):
    reasons, values = [], {}
    try:
        for source, target in (
            ('totalWalletBalance', 'wallet_balance_usdt'),
            ('totalMarginBalance', 'margin_balance_usdt'),
            ('totalUnrealizedProfit', 'unrealized_pnl_usdt'),
            ('availableBalance', 'available_balance_usdt'),
        ):
            value = Decimal(str(snapshot[source]))
            if not value.is_finite():
                raise ValueError('nonfinite')
            values[target] = str(value)
        if (Decimal(values['wallet_balance_usdt']) + Decimal(values['unrealized_pnl_usdt'])
                != Decimal(values['margin_balance_usdt'])):
            reasons.append('classic_snapshot_balance_disagrees')
        assets = snapshot.get('assets')
        single = isinstance(assets, list) and bool(assets) and all(
            row.get('asset') == 'USDT' or (
                Decimal(str(row.get('walletBalance', 0))) == 0
                and Decimal(str(row.get('unrealizedProfit', 0))) == 0) for row in assets)
        if not single:
            reasons.append('classic_single_usdt_required')
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
        reasons.append('classic_snapshot_invalid')
    return values, reasons


async def capture_classic_observation(client, state_dir, *, account_id, expected_uid_sha256):
    """Collect without DB/attribution dependencies using a trusted identity binding.

    Callers must retain their independent risk gate and run this on its own task.
    No shield hides cancellation: an interrupted HTTP request leaves a real gap;
    once a response arrives, publication has no await/cancellation boundary.
    """
    if (not isinstance(client, ReadOnlyBinanceClient) or client.use_unified_account
            or client.testnet or client.base_url.rstrip('/') != 'https://fapi.binance.com'):
        raise ValueError('classic_readonly_production_client_required')
    if (not isinstance(account_id, str) or not account_id.strip()
            or not isinstance(expected_uid_sha256, str) or len(expected_uid_sha256) != 64
            or any(char not in '0123456789abcdef' for char in expected_uid_sha256)):
        raise ValueError('classic_observation_identity_binding_required')
    root = Path(state_dir) / 'classic-observations'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Account-scoped OS lock survives multiple scheduler instances; process exit
    # releases it. Nonblocking admission never stalls another minute job.
    lock_name = hashlib.sha256(account_id.encode()).hexdigest() + '.lock'
    with (root / lock_name).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('classic_observation_writer_busy') from exc
        try:
            await verify_trading_mode(client, require_can_trade=False)
            uid = await signed_spot_uid_sha256(client, require_classic_read=True)
            if uid != expected_uid_sha256:
                raise ValueError('classic_account_identity_mismatch')
            probe = getattr(client, '_classic_clock_probe', None)
            start_mono = _mono_ms()
            started = int(time.time()*1000)
            snapshot = await client._request('GET', '/fapi/v3/account', signed=True)
            observed = int(time.time()*1000)
            end_mono = _mono_ms()
            if not isinstance(snapshot, dict):
                raise ValueError('classic_snapshot_response_invalid')
            values, reasons = _snapshot_checks(snapshot)
            if observed < started or observed - started > 120000:
                reasons.append('classic_snapshot_request_time_invalid')
            record = dict(schema_version=1, account_id=account_id, account_mode='classic',
                uid_sha256=uid, identity_source='signed:GET /api/v3/account',
                source='signed:GET /fapi/v3/account',
                credential_fingerprint=hashlib.sha256(client._api_key.encode()).hexdigest(),
                request_started_at_ms=started, observed_at_ms=observed,
                timestamp_source='local_response_received', raw_snapshot=snapshot,
                raw_snapshot_sha256=_digest(snapshot), status='PENDING_VERIFICATION',
                shadow_only=True, financial_evidence_verified=False,
                snapshot_checks_passed=not reasons, reasons=reasons, **values)
            record.update(clock_fields(probe, started, observed, start_mono, end_mono))
            record['sample_id'] = _digest(record)
            if not reasons:
                tap.account('main',uid,snapshot,(started,start_mono),'shadow',probe,(observed,end_mono))
            append_classic_observation(state_dir, record)
            return record
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
