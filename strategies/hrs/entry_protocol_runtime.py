"""Committed, exclusive HRS boot and transport permissions; never place an order.

Entry callers already hold RiskPolicyStore's account fence. The idle registrar
uses that same fence before calling runtime_claim. A cache is proof of this
process's own successful commit, never permission adopted from a database row.
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

import asyncpg
from shared.binance_api import LocalOrderValidationError
from .entry_protocol_contract import VERSION, GUARD_FILES, RUNTIME_AUDIT_SQL, profile_digest, profile_fingerprint

ROOT = Path(__file__).resolve().parents[2]
_claims = {}
_locks = {}
_pid = os.getpid()
_boot_id = str(uuid.uuid4())

ADMISSION_SELECT = """SELECT a.*,f.kind AS profile_kind,f.payload AS profile,
 f.created_by AS profile_owner,f.observed_at AS profile_at,
 EXISTS(SELECT FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id
  AND e.slot_id=a.slot_id AND e.generation=a.generation
  AND e.kind IN ('stopped','missing','source_denied','continuity_gap')) AS fenced
 FROM trading.entry_protocol_runtime_admission a
 JOIN trading.entry_activity_source_fact f ON f.id=a.profile_boundary_id
 WHERE a.account_id=$1 AND a.slot_id=$2 ORDER BY a.generation DESC LIMIT 1"""
BOOT_SELECT = """SELECT * FROM trading.entry_protocol_boot_claim
 WHERE account_id=$1 AND slot_id=$2 AND generation=$3"""


def _deny(reason):
    raise LocalOrderValidationError('hrs_entry_runtime:' + reason)


def _credential_fingerprint(client):
    key = getattr(client, '_api_key', None)
    if not isinstance(key, str) or not key.strip():
        _deny('credential_missing')
    return hashlib.sha256(key.strip().encode()).hexdigest()


def _object(value):
    value = json.loads(value, parse_float=Decimal) if isinstance(value, str) else value
    if not isinstance(value, dict):
        _deny('invalid_profile')
    return value


def _identity(client):
    account = getattr(client, 'entry_capture_account_id', None)
    slot = getattr(client, 'entry_capture_slot', None)
    try:
        parsed = str(uuid.UUID(slot))
    except (ValueError, TypeError, AttributeError):
        _deny('runtime_slot_missing')
    if not isinstance(account, str) or not account or slot != parsed:
        _deny('runtime_identity_invalid')
    return account, slot


def _process_identity():
    global _pid, _boot_id
    if _pid != os.getpid():
        for value in _claims.values():
            value.valid = False
        _claims.clear()
        _locks.clear()
        _pid, _boot_id = os.getpid(), str(uuid.uuid4())
    return _boot_id


def _validate_profile(admission, client):
    body = _object(admission['profile'])
    account, _ = _identity(client)
    if (admission['profile_kind'] != 'capture_boundary'
            or admission['profile_owner'] not in ('postgres','trading_migration_admin','trading_bootstrap_admin')
            or body.get('source_version') != VERSION or body.get('account_id') != account
            or body.get('credential_fingerprint') != _credential_fingerprint(client)
            or type(getattr(client, 'use_unified_account', None)) is not bool
            or body.get('account_mode') != ('portfolio_margin' if client.use_unified_account else 'classic_um')
            or body.get('profile_hash') != admission['profile_hash']
            or profile_digest(body) != admission['profile_hash']
            or not body.get('reviewed_by')
            or not re.fullmatch('[a-f0-9]{40}', body.get('release_sha',''))
            or not re.fullmatch('[a-f0-9]{64}',body.get('installation_baseline_digest',''))
            or not re.fullmatch('[a-f0-9]{64}',body.get('daemon_epoch',''))):
        _deny('profile_identity_mismatch')
    try:
        expected = body['guard_files']
        boot = str(uuid.UUID(body['host_boot_id']))
        actual_boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if (set(expected) != set(GUARD_FILES) or boot != actual_boot
                or any(not re.fullmatch('[a-f0-9]{64}',v) for v in expected.values())
                or profile_fingerprint(ROOT) != expected):
            _deny('profile_source_mismatch')
    except LocalOrderValidationError:
        raise
    except Exception as exc:
        raise LocalOrderValidationError('hrs_entry_runtime:profile_unavailable') from exc


@dataclass
class _Fence:
    account_id: str
    slot_id: str
    generation: int
    boot_id: str
    admission_id: int
    profile_hash: str
    credential_fingerprint: str
    pid: int
    valid: bool = True


def _result(fence):
    return dict(account_id=fence.account_id,slot_id=fence.slot_id,generation=fence.generation,
        boot_id=fence.boot_id,admission_id=fence.admission_id,profile_hash=fence.profile_hash,fence=fence)


def runtime_receipt_valid(claim, client):
    try:
        account, slot = _identity(client)
        value = claim['fence']
        return (isinstance(value, _Fence) and value.valid and value.pid == os.getpid()
                and _claims.get((account,slot)) is value
                and value.credential_fingerprint == _credential_fingerprint(client)
                and all(claim.get(key) == getattr(value,key) for key in
                        ('account_id','slot_id','generation','boot_id','admission_id','profile_hash')))
    except Exception:
        return False


def evidence_database(db):
    """Never borrow a pool occupied by callers holding account policy locks."""
    evidence = getattr(db, 'entry_protocol_db', None)
    if (evidence is None or evidence is db
            or (getattr(db, 'pool', None) is not None
                and getattr(evidence, 'pool', None) is db.pool)):
        _deny('independent_storage_required')
    return evidence


async def runtime_claim(db, client):
    """Commit before returning; callers hold the existing account policy fence."""
    boot = _process_identity()
    account, slot = _identity(client)
    pool = getattr(evidence_database(db), 'pool', None)
    if pool is None:
        _deny('storage_unavailable')
    lock = _locks.setdefault((asyncio.get_running_loop(),account,slot),asyncio.Lock())
    async with lock:
        cached = _claims.get((account,slot))
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    if await conn.fetchval('SELECT current_user') != 'trading_user':
                        _deny('business_principal_required')
                    audit = await conn.fetchrow(RUNTIME_AUDIT_SQL)
                    if not audit or audit['healthy'] is not True:
                        _deny('capture_storage_audit_failed')
                    row = await conn.fetchrow(ADMISSION_SELECT,account,uuid.UUID(slot))
                    if not row or row['created_by'] != 'entry_protocol_reviewer' or row['fenced']:
                        _deny('admission_missing_or_fenced')
                    if row['credential_fingerprint'] != _credential_fingerprint(client):
                        _deny('credential_mismatch')
                    _validate_profile(row, client)
                    generation = row['generation']
                    if cached is not None:
                        if (not cached.valid or cached.generation != generation or cached.admission_id != row['id']
                                or cached.profile_hash != row['profile_hash']):
                            cached.valid = False
                            _deny('runtime_rearmed_while_process_alive')
                        previous = await conn.fetchrow(BOOT_SELECT,account,uuid.UUID(slot),generation)
                        if (not previous or str(previous['boot_id']) != cached.boot_id
                                or previous['created_by'] != 'trading_user'):
                            _deny('committed_boot_missing')
                        return _result(cached)
                    # An existing DB claim is never adopted, even if it presents
                    # the same UUID. Only this process's successful commit is cached.
                    if await conn.fetchrow(BOOT_SELECT,account,uuid.UUID(slot),generation):
                        _deny('boot_already_claimed')
                    await conn.execute("""INSERT INTO trading.entry_protocol_boot_claim
                        (account_id,slot_id,generation,boot_id,credential_fingerprint)
                        VALUES($1,$2,$3,$4,$5)""",account,uuid.UUID(slot),generation,
                        uuid.UUID(boot),_credential_fingerprint(client))
                    pending = _Fence(account,slot,generation,boot,row['id'],row['profile_hash'],
                                     row['credential_fingerprint'],os.getpid())
            # The independent connection transaction has committed here.
            _claims[(account,slot)] = pending
            return _result(pending)
        except LocalOrderValidationError:
            if cached is not None:
                cached.valid = False
            raise
        except asyncpg.UniqueViolationError as exc:
            raise LocalOrderValidationError('hrs_entry_runtime:boot_already_claimed') from exc
        except Exception as exc:
            # An unavailable store denies this call, but does not contradict
            # this process's already committed boot. The next call still runs
            # every catalog/profile/admission/boot check before reuse. Explicit
            # validation denials above permanently fence the local proof. A
            # first boot whose commit is uncertain is never cached or adopted.
            raise LocalOrderValidationError('hrs_entry_runtime:storage_unavailable') from exc


async def persist_transport_receipt(db, client, row, claim, source_fact, *, side, order_type):
    """Persist permission, not execution. A client intent may authorize one write."""
    if not runtime_receipt_valid(claim,client):
        _deny('runtime_receipt_fenced')
    account, slot = _identity(client)
    receipt = uuid.uuid4()
    try:
        quantity = Decimal(str(row['quantity']))
        price = Decimal(str(row['price'])) if order_type == 'LIMIT' else None
        if not quantity.is_finite() or quantity <= 0 or price is not None and (not price.is_finite() or price<=0):
            _deny('invalid_transport_geometry')
        storage = evidence_database(db)
        async with storage.pool.acquire() as conn:
            async with conn.transaction():
                if await conn.fetchval('SELECT current_user') != 'trading_user':
                    _deny('business_principal_required')
                saved = await conn.fetchrow("""INSERT INTO trading.entry_protocol_transport_receipt
                 (receipt_id,account_id,client_order_id,intent_fact_id,slot_id,generation,boot_id,
                  profile_hash,symbol,side,quantity,order_type,limit_price)
                 VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                 RETURNING receipt_id,admitted_at""",receipt,account,row['client_order_id'],int(source_fact['id']),
                 uuid.UUID(slot),claim['generation'],uuid.UUID(claim['boot_id']),claim['profile_hash'],
                 row['symbol'],side,quantity,order_type,price)
        # The proof is not usable while its transaction is still open.
        if not runtime_receipt_valid(claim,client):
            _deny('runtime_receipt_fenced')
        return dict(receipt_id=str(saved['receipt_id']),admitted_at=saved['admitted_at'])
    except LocalOrderValidationError:
        raise
    except asyncpg.UniqueViolationError as exc:
        raise LocalOrderValidationError('hrs_entry_runtime:transport_already_admitted') from exc
    except Exception as exc:
        raise LocalOrderValidationError('hrs_entry_runtime:transport_persistence_failed') from exc
