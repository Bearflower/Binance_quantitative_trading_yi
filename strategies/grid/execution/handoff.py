"""Offline D4 verifier. No live adapter, migration, transfer or start permission."""
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import sqlite3

from .audit import inspect_journal
from .store import ExecutionLock


@dataclass(frozen=True)
class Evidence:
    account: str
    sequence: int
    observed_ms: int
    positions: tuple  # net, long, short. Each must independently be flat.
    pending: int
    stops: int
    unknown: int
    cancels: int
    orders: int
    risk: str
    transfers: str
    # The historical exception requires explicit independent observations.
    # Defaults leave every old caller blocked on the full journal.
    checked_cursor: str = ''
    checked_ledger: bytes = b''
    stream_ready: bool = False
    market_current: bool = False
    risk_current: bool = False
    all_orders_checked: bool = False
    all_stops_checked: bool = False
    trades_reconciled: bool = False
    no_deferral: bool = False
    single_writer: bool = False
    rollover_proof: str | None = None
    increment: dict | None = None


def _snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        identity, = db.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
        cursor, = db.execute("SELECT decision_id FROM execution_cursor WHERE id=1").fetchone()
        transfer, = db.execute("SELECT transfer_fingerprint FROM equity_checkpoint ORDER BY id DESC LIMIT 1").fetchone()
        digest = hashlib.sha256()
        for sql in db.iterdump():
            raw = sql.encode()
            digest.update(len(raw).to_bytes(8, 'big'))
            digest.update(raw)
        return identity, cursor, transfer, digest.digest()


def _closed_direct_exit(path, cursor):
    """Narrow offline proof for one completed entry and its full closing exit.

    Never net unrelated rounds or retire an unallocated reverse obligation.
    All other histories retain their original conservative blockers.
    """
    if not cursor:
        return False
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        epochs = db.execute('SELECT * FROM grid_epoch').fetchall()
        if (len(epochs)!=1 or epochs[0]['status']!='CLOSED'
                or epochs[0]['decision_id']!=cursor
                or db.execute('SELECT 1 FROM pair').fetchone()):
            return False
        orders = db.execute('SELECT * FROM order_intent ORDER BY rowid').fetchall()
        fills = db.execute('SELECT * FROM fill ORDER BY rowid').fetchall()
        if (len(fills)!=2 or [o['role'] for o in orders]!=['ENTRY','EXIT']
                or orders[0]['side']==orders[1]['side'] or orders[1]['level_index']>=0
                or len({o['exchange_order_id'] for o in orders})!=2
                or len({f['trade_id'] for f in fills})!=2):
            return False
        qty = Decimal(orders[0]['quantity'])
        for order, fill in zip(orders, fills):
            price = Decimal(fill['price'])
            if (order['epoch_id']!=epochs[0]['id'] or order['status']!='FILLED'
                    or not order['exchange_order_id'] or not fill['trade_id']
                    or not price.is_finite() or price<=0
                    or order['client_order_id']!=fill['client_order_id']
                    or order['exchange_order_id']!=fill['exchange_order_id']
                    or not qty.is_finite() or qty<=0
                    or any(Decimal(x)!=qty for x in (order['quantity'],order['executed_qty'],fill['quantity']))):
                return False
        return True


def verify_isolated(path, versions, sample, read_version, clock_ms, max_age_ms):
    """Return blockers, never an execution token. Inputs are offline test adapters.

    Hold the staging execution lock over both observations. Each reader must
    independently decode the same account, cursor, outstanding count and locks.
    External observations cannot authorize an actual handoff after lock release.
    """
    try:
        path = Path(path).resolve(strict=True)
        source, target = versions
        if ('deployed' in versions or 'F9' in versions) and {source,target} != {'deployed','F9'}:
            return ['inputs']
        if (source == target or not {source, target} <= {'B0','F3','F4','F5','F6','F7','F9','deployed','H','I'}
                or type(max_age_ms) is not int or max_age_ms <= 0):
            return ['inputs']
        lock = path.with_name('grid_execution.lock')
        if lock.is_symlink():
            return ['writer']
        with ExecutionLock(lock) as guard:
            held = os.fstat(guard.file.fileno())
            original = path.stat()
            before = _snapshot(path)
            identity, cursor, transfer, _ = before
            if not identity or not transfer:
                return ['identity']
            last = None
            for _ in range(2):
                row = sample()
                if (not isinstance(row, Evidence) or row.account != identity
                        or row.risk != 'ALLOW' or row.transfers != transfer
                        or type(row.sequence) is not int or row.sequence <= 0
                        or type(row.observed_ms) is not int or row.observed_ms <= 0
                        or not 0 <= clock_ms()-row.observed_ms <= max_age_ms):
                    return ['invalid_observation']
                if last and (row.sequence <= last.sequence or row.observed_ms <= last.observed_ms):
                    return ['stale_observation']
                if (not isinstance(row.positions, tuple) or len(row.positions) != 3
                        or any(Decimal(str(v)) != 0 for v in row.positions)
                        or any(type(n) is not int or n != 0 for n in
                               (row.orders, row.stops, row.cancels, row.pending, row.unknown))):
                    return ['unsettled']
                if last and ((last.increment is None)!=(row.increment is None) or
                             (row.increment is not None and row.increment['end']<=last.increment['end'])):
                    return ['increment_stale']
                blockers = set(inspect_journal(path)) - {'external_proof_required'}
                if (blockers == {'fill','pending_obligation'} and ('F6' in versions or 'F7' in versions or 'F9' in versions)
                        and _closed_direct_exit(path, cursor)):
                    blockers.clear()
                if 'F9' in versions:
                    # The deployed reader can miss rejected pairs. Use this
                    # package's scanner in BOTH directions, independently of
                    # caller-provided counts. Only the exact frozen evidence may qualify.
                    from .audit import _scan
                    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as journal:
                        journal.execute("PRAGMA query_only=ON")
                        journal.execute("BEGIN")
                        if journal.execute("""SELECT 1 FROM protection WHERE status IS NULL
                                OR status NOT IN ('CANCELED','TRIGGERED','EXPIRED') LIMIT 1""").fetchone():
                            blockers.add('protection')
                        flagged = {k:r for k,r in _scan(journal).items() if r['blocked']}
                        flags = list(flagged.values())
                        if flags and not (len(flags)==1 and flags[0]['reasons']==['residual']
                                          and _closed_direct_exit(path,cursor)):
                            blockers.add('pending_obligation')
                        from .history_window import RAW, matches
                        from .incremental_audit import incremental_window
                        if (blockers == RAW and row.checked_cursor == cursor and row.checked_ledger == before[3]
                                and all(v is True for v in (row.stream_ready, row.market_current,
                                    row.risk_current, row.all_orders_checked, row.all_stops_checked,
                                    row.trades_reconciled, row.no_deferral, row.single_writer))
                                and (incremental_window(journal,row.increment,row.observed_ms)
                                     if row.increment is not None else
                                     matches(journal, flagged, observed_ms=row.observed_ms,
                                             rollover_proof=row.rollover_proof))):
                            # An exact record comparison does not change inspect_journal,
                            # either version reader, or the on-disk obligations.
                            blockers.difference_update(RAW)
                if blockers:
                    return sorted(blockers)
                for version in versions:
                    reply = (read_version(version, path, row.increment)
                             if version=='F9' and row.increment is not None else read_version(version, path))
                    if (reply != (version, identity, cursor, 0, False)
                            or type(reply[3]) is not int or reply[4] is not False):
                        return ['reader_disagreement']
                if (_snapshot(path) != before or not os.path.samestat(original, path.stat())
                        or not os.path.samestat(held, lock.lstat())):
                    return ['ledger_or_writer_changed']
                if not 0 <= clock_ms()-row.observed_ms <= max_age_ms:
                    return ['expired']
                last = row
            return []
    except (ArithmeticError, sqlite3.Error, OSError, RuntimeError, TypeError, ValueError, LookupError):
        return ['unverified']
