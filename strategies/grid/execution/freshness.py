"""Foreign snapshot diagnostics for handoff, never an order authorization."""
from decimal import Decimal, InvalidOperation
import json
import re
import time

from .policy import grid_candles_current, grid_signal_usable


def latest(store):
    row = store.conn.execute(
        "SELECT decision_id,payload_json FROM decisions ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return dict(json.loads(row[1]), decision_id=row[0]) if row else None


def request_refresh(store, at=None):
    """Persist a foreign barrier only on an unbound, isolated staging ledger."""
    at = int(time.time() * 1000) if at is None else at
    if type(at) is not int or at <= 0:
        raise ValueError("invalid refresh time")
    store.conn.execute("SAVEPOINT grid_refresh_staging")
    try:
        if store.conn.execute("""SELECT 1 FROM schema_meta WHERE key='account_identity'
                UNION ALL SELECT 1 FROM grid_epoch LIMIT 1""").fetchone():
            raise RuntimeError("cannot stage a refresh on an execution journal")
        store.conn.execute("""INSERT INTO schema_meta(key,value) VALUES ('grid_refresh_after',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            WHERE CAST(value AS INTEGER) < CAST(excluded.value AS INTEGER)""", (str(at),))
    except BaseException:
        store.conn.execute("ROLLBACK TO grid_refresh_staging")
        raise
    finally:
        store.conn.execute("RELEASE grid_refresh_staging")


def refresh_due(store):
    bounds = [int(r[0]) for r in store.conn.execute("""SELECT value FROM schema_meta
        WHERE key IN ('grid_refresh_after','stop_signal_cutoff_ms','position_recovery_cutoff_ms')""")]
    start = (latest(store) or {}).get("snapshot_started_ms")
    return bool(bounds) and (type(start) is not int or start <= max(bounds))


def entry_current(store, decision, at):
    """Compare foreign evidence only. Do not substitute for the execution policy."""
    try:
        if store.conn.execute("SELECT 1 FROM schema_meta WHERE key='grid_flat_read_deferred'").fetchone():
            return False
        row = latest(store)
        if not row or not decision or any(decision.get(k) != v for k, v in row.items()):
            return False
        if refresh_due(store) or not grid_signal_usable(row, at) or not grid_candles_current(row, at):
            return False
        if not valid_history(row):
            return False
        version = row['market_analysis']['history_version']
        expected = store.conn.execute("SELECT value FROM schema_meta WHERE key='grid_history_version'").fetchone()
        return ((not expected or expected[0] == version)
                and type(row['snapshot_started_ms']) is int
                and 0 < row['snapshot_started_ms'] <= row['calculated_at_ms'] <= at)
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return False


def valid_history(row):
    """Structural check for a foreign closed-hour checkpoint, not trading permission."""
    try:
        ma = row['market_analysis']
        version = ma['history_version']
        if (ma['history_ready'] is not True or ma['history_symbol'] != row['symbol']
                or ma['state'] != row['state'] or ma['history_source'] != 'closed_1h_100'
                or not re.fullmatch(r'closed-v1-[a-f0-9]{16}', version)):
            return False
        end = row['last_closed_kline_ms']['1h']
        values = [Decimal(str(v)) for v in ma['adx_values']]
        return (type(end) is int and end > 0 and (end+1) % 3600000 == 0
                and len(values) >= 3
                and list(ma['adx_times']) == [end - i*3600000 for i in reversed(range(len(values)))]
                and all(v.is_finite() and 0 <= v <= 100 for v in values)
                and values[-1] == Decimal(str(ma['adx_1h']))
                and values[-1]-values[0] == Decimal(str(ma['adx_delta'])))
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return False
