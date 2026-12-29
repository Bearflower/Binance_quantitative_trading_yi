"""Offline-only match for the single audited 44-round ledger, not a writer permit."""
import hashlib
import json
from decimal import Decimal

from .window_manifest import ITEMS, TABLES

RAW = frozenset(('fill','metadata','order_intent','pair','pending_obligation',
                 'protection_cleanup','unverified_source'))


def digest(value):
    def encode(obj):
        if isinstance(obj, Decimal):
            return {'decimal':str(obj)}
        raise TypeError()
    raw = json.dumps(value, sort_keys=True, separators=(',',':'), default=encode, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def evidence(db, flags):
    meta = dict(db.execute('SELECT key,value FROM schema_meta'))
    identity = meta['account_identity']
    if not identity or json.loads(meta['grid_read_events']) not in ({}, []):
        raise ValueError('unresolved events')
    proof = json.loads(meta.pop('grid_read_verified'))
    if (proof['identity']!=identity or proof['epoch'] is not None or proof['stop'] is not None
            or Decimal(proof['position']) != 0 or type(proof.pop('observed_ms')) is not int):
        raise ValueError('flat proof')
    # The only mutable read proof field is its sample time. No prefix-based
    # exclusions for unknown recovery, quota or safety metadata.
    tables = {'metadata':digest([meta,proof])}
    for tab in ('grid_epoch','order_intent','fill','pair','protection','protection_cleanup',
                'grid_stream_restore','grid_move','grid_retired_obligation','grid_price_level',
                'grid_trailing','decisions','execution_cursor'):
        tables[tab]=digest([tuple(r) for r in db.execute('SELECT rowid,* FROM '+tab+' ORDER BY rowid')])
    tables['schema']=digest([tuple(r) for r in db.execute(
        'SELECT type,name,sql FROM sqlite_master ORDER BY type,name')])
    risk=db.execute('''SELECT day_beijing,baseline_equity,baseline_verified,transfer_fingerprint
                       FROM equity_checkpoint ORDER BY id DESC LIMIT 1''').fetchone()
    tables['risk']=digest(tuple(risk))
    links={}
    for p in db.execute('SELECT * FROM pair ORDER BY rowid'):
        for k in (p['source_client_order_id'],p['reverse_client_order_id']):
            links.setdefault(k,[]).append(tuple(p))
    fills={}
    for f in db.execute('SELECT * FROM fill ORDER BY rowid'):
        fills.setdefault(f['client_order_id'],[]).append(tuple(f))
    items={}
    for row in db.execute('SELECT rowid AS seq,* FROM order_intent ORDER BY rowid'):
        k=row['client_order_id']
        if k in flags:
            items[row['seq']]=digest([identity,dict(row),flags[k],links.get(k,[]),fills.get(k,[])])
    if len(items)!=len(flags):
        raise ValueError('missing source')
    return tables,items


def matches(db, flags, *, observed_ms=None, rollover_proof=None):
    if len(ITEMS)!=52 or len(flags)!=52:
        return False
    try:
        if observed_ms is not None:
            # A proof written after either independent sample cannot prove that sample.
            raw, = db.execute("SELECT value FROM schema_meta WHERE key='grid_read_verified'").fetchone()
            stamp = json.loads(raw)['observed_ms']
            if type(stamp) is not int or type(observed_ms) is not int or not 0 < stamp <= observed_ms:
                return False
        tables,items=evidence(db,flags)
        if items != ITEMS:
            return False
        changed = {k for k in tables if tables[k] != TABLES[k]}
        if 'risk' in changed:
            if not _rollover(db, observed_ms, rollover_proof):
                return False
            changed.remove('risk')
        elif observed_ms is not None and observed_ms >= _ANCHOR_TIME:
            if _day(observed_ms) != _day(_ANCHOR_TIME):
                return False
        if not changed:
            return True
        return changed == {'metadata','decisions','execution_cursor'} and _flat_extension(db)
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
        return False


# From the reviewed round-44 snapshot, never from the input under examination.
_PREFIX = 621
_RECEIPT_MS = 1797775570224
_HOUR = 3600000


def _flat_extension(db):
    """Prove the original prefix, then validate each additional hourly observation.

    Build the comparison in memory only. Never move the actual cursor, edit
    the manifest, or change the digest consumed by the two-observation gate.
    """
    from .risk_evidence import PREFIX, STATES, snapshot
    from .store import _validate

    rows = [tuple(r) for r in db.execute('SELECT rowid,* FROM decisions ORDER BY rowid')]
    if len(rows) <= _PREFIX or digest(rows[:_PREFIX]) != TABLES['decisions']:
        return False
    anchor, latest = rows[_PREFIX-1], rows[-1]
    cursor = [tuple(r) for r in db.execute('SELECT rowid,* FROM execution_cursor ORDER BY rowid')]
    if cursor != [(1, 1, latest[1])] or digest([(1, 1, anchor[1])]) != TABLES['execution_cursor']:
        return False

    meta = dict(db.execute('SELECT key,value FROM schema_meta'))
    proof = json.loads(meta.pop('grid_read_verified'))
    read_time = proof.pop('observed_ms')
    reference = snapshot(db, 0)
    if (reference['engine']['state'] != 'FLAT' or reference['engine']['lock_reason'] is not None
            or reference['epoch'] or reference['active_epoch_count'] or reference['orders']
            or reference['protections'] or Decimal(reference['position']) != 0):
        return False

    anchor_event = json.loads(meta[PREFIX+anchor[1]])
    if reference['engine'] != anchor_event['after']['engine']:
        return False
    previous = anchor
    end = _RECEIPT_MS
    for seq, key, calc, raw, config, created in rows[_PREFIX:]:
        payload = json.loads(raw)
        _validate(payload)
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                               separators=(',', ':'), allow_nan=False)
        if (raw != canonical or key != 'grid-' + hashlib.sha256((raw+config).encode()).hexdigest()[:32]
                or config != anchor[4] or seq != previous[0]+1 or type(calc) is not int
                or type(created) is not int or calc != payload['calculated_at_ms']
                or calc//_HOUR != previous[2]//_HOUR+1 or not end < calc <= created
                or payload['state'] not in STATES or payload['executable'] is not True):
            return False
        for tf, span in [('15m',900000), ('1h',_HOUR), ('4h',4*_HOUR)]:
            if payload['last_closed_kline_ms'][tf] != calc//span*span-1:
                return False
        # Only remove the exact key of a validated appended row from the
        # comparison copy. All unrelated metadata must still hash identically.
        event = dict(version=1, decision=dict(decision_id=key, state=payload['state'],
                     calculated_at_ms=calc, config_hash=config, executable=True))
        encoded = meta.pop(PREFIX+key)
        actual = json.loads(encoded)
        end = created
        for phase in ('before','after'):
            stamp = actual[phase]['observed_ms']
            if type(stamp) is not int or not end <= stamp < (calc//_HOUR+1)*_HOUR:
                return False
            event[phase] = dict(reference, observed_ms=stamp)
            end = stamp
        if json.dumps(event, sort_keys=True) != encoded:
            return False
        previous = (seq, key, calc)

    receipt_key = 'signal_execution_receipt_v1'
    receipt = json.loads(meta[receipt_key])
    if (json.dumps(receipt, ensure_ascii=False) != meta[receipt_key]
            or receipt['decision_id'] != latest[1] or receipt['signal_state'] != payload['state']
            or type(receipt['updated_at_ms']) is not int
            or not end <= receipt['updated_at_ms'] <= read_time
            or receipt['state'] != 'FLAT' or receipt['risk'] != 'ALLOW'
            or receipt['processed'] is not True or receipt['stream_ready'] is not True):
        return False
    # Reconstruct only the overwritten receipt fields. Its remaining bytes
    # (including account balances, reduction, leverage and sizing) are pinned.
    receipt.update(decision_id=anchor[1], updated_at_ms=_RECEIPT_MS,
                   signal_state=json.loads(anchor[3])['state'])
    meta[receipt_key] = json.dumps(receipt, ensure_ascii=False)
    return digest([meta, proof]) == TABLES['metadata']


# Additional continuity anchor from the already checked flat 23:05 copy.
# The approved risk digest, all 52 items and all other table pins stay intact.
_ANCHOR_TIME = 1797779120302
_ANCHOR_HASH = 'd748eb2692fb9e0a567ea3be87d23fd0fcbda7c41f0113d0111880e841b6e45d'


def _day(ms):
    from .risk import beijing_day
    return beijing_day(ms)


def _rollover(db, observed_ms, proof):
    """Accept only a continuous flat handoff with unchanged equity and peak."""
    from .risk import beijing_day_start_ms
    rows = db.execute('SELECT * FROM equity_checkpoint WHERE id>=70812 ORDER BY id')
    first = next(rows, None)
    if not first or digest(tuple(first)) != _ANCHOR_HASH:
        return False
    seq, day, baseline, verified, equity, peak, transfer, stamp = first
    if digest((day, baseline, verified, transfer)) != TABLES['risk'] or transfer != 'none':
        return False
    for row in rows:
        i, current, base, valid, value, high, fingerprint, ts = row
        if (i != seq+1 or type(ts) is not int or not stamp < ts <= stamp+60000
                or valid != 1 or value != equity or high != peak
                or fingerprint != transfer or _day(ts) != current):
            return False
        if day != current:
            if ts - beijing_day_start_ms(ts) > 60000:
                return False
            baseline = equity
        if base != baseline:
            return False
        seq, day, stamp = i, current, ts
    if day == _day(_ANCHOR_TIME):
        return False
    # A structural reader alone never issues a handoff permit. Both actual
    # observations must independently bind a complete, empty income window
    # and the exchange's flat equity to this wallet, day and observation.
    if observed_ms is None:
        return True
    identity, = db.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
    return (stamp <= observed_ms <= stamp+60000 and day == _day(observed_ms)
            and proof == digest([identity, _ANCHOR_TIME, observed_ms, day,
                                str(Decimal(equity).normalize()), 'empty-income']))
