"""Offline only. No order, migration or permission to start a writer."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3

from .store import SCHEMA_VERSION


def remaining(facts, side, pause, allocations):
    """One source of type temporary reduction. Times refer to execution, not delivery."""
    seen = {}
    eligible = Decimal(0)
    if side not in ('BUY','SELL') or type(pause) is not int:
        raise ValueError('unknown boundary')
    for key, direction, timestamp, amount in facts:
        quantity = Decimal(amount)
        if (not key or direction != side or type(timestamp) is not int or timestamp == pause
                or not quantity.is_finite() or quantity <= 0):
            raise ValueError('ambiguous execution')
        if key in seen:
            if seen[key] != (timestamp, quantity):
                raise ValueError('conflicting fact')
            continue
        seen[key] = (timestamp, quantity)
        if timestamp < pause:
            eligible += quantity
    for status, qty, filled in allocations:
        qty, filled = Decimal(qty), Decimal(filled)
        if not qty.is_finite() or not filled.is_finite() or not 0 <= filled <= qty:
            raise ValueError('invalid allocation')
        if status == 'FILLED' and filled != qty:
            raise ValueError('inconsistent final fill')
        eligible -= filled if status in ('FILLED','CANCELED','EXPIRED') else qty
    if eligible < 0:
        raise ValueError('overallocated')
    return eligible


def inspect_journal(path):
    """Conservative blockers for an isolated snapshot in either direction.
    No positive permission: outside position, orders, risk cursor and writer
    exclusion cannot be established from a journal alone.
    """
    reasons = {'external_proof_required'}
    uri = Path(path).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        meta = dict(db.execute('SELECT key,value FROM schema_meta'))
        # 允许当前 v6（SCHEMA_VERSION）与历史 v5 快照：inspect_journal 用于隔离/历史
        # 快照审计，v5 冻结库仍可读；v5 库天然没有 risk_cycle 表，下方表循环按存在性处理。
        allowed_versions = ('5', str(SCHEMA_VERSION))
        if meta.get('version') not in allowed_versions or set(meta)-{'version','account_identity'}:
            reasons.add('metadata')
        if not meta.get('account_identity'):
            reasons.add('identity')
        if db.execute('SELECT state,lock_reason FROM engine_state').fetchall() != [('FLAT',None)]:
            reasons.add('state')
        for table, condition in (
            ('grid_epoch',"status!='CLOSED'"),
            ('order_intent',"status NOT IN ('CANCELED','FILLED','EXPIRED')"),
            ('protection',"status NOT IN ('CANCELED','TRIGGERED','EXPIRED')"),
            ('pair','1'), ('fill','1'), ('order_event_failure','1'),
            ('protection_cleanup','1'), ('grid_move',"stage!='DONE'"),
            # risk_cycle 非空即 blocker：隔离/历史快照审计时，存在已归档周期说明
            # 该库并非干净 LOCKED 基线（v5 库无此表，按存在性跳过）。
            ('risk_cycle','1')):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                if db.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1').fetchone():
                    reasons.add(table)
        cursor = db.execute('SELECT id,decision_id FROM execution_cursor').fetchall()
        newest = db.execute('SELECT decision_id FROM decisions ORDER BY rowid DESC LIMIT 1').fetchone()
        if cursor != [(1, newest[0] if newest else None)]:
            reasons.add('cursor')
        if not db.execute('SELECT baseline_verified FROM equity_checkpoint ORDER BY id DESC LIMIT 1').fetchone() == (1,):
            reasons.add('risk')
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',) or db.execute('PRAGMA foreign_key_check').fetchone():
            reasons.add('integrity')
        for item in _scan(db).values():
            if item['remaining'] is None:
                reasons.add('unverified_source')
            elif item['blocked']:
                reasons.add('pending_obligation')
    return sorted(reasons)


def _scan(db):
    """Raw per-source evidence, not tradable quantity. Never calls the engine."""
    from collections import defaultdict
    db.row_factory = sqlite3.Row
    orders = {r['client_order_id']: r for r in db.execute('SELECT * FROM order_intent')}
    markers = dict(db.execute('SELECT key,value FROM schema_meta'))
    done = {'FILLED', 'CANCELED', 'EXPIRED'}
    issues = defaultdict(set)
    facts = defaultdict(Decimal)
    reserved = defaultdict(Decimal)
    consumed = defaultdict(Decimal)
    linked = set()
    children = defaultdict(list)
    for row in db.execute('SELECT * FROM fill'):
        key = row['client_order_id']
        value = Decimal(row['quantity'])
        if (key not in orders or not value.is_finite() or value <= 0
                or row['exchange_order_id'] != orders[key]['exchange_order_id']):
            issues[key].add('invalid_fill')
        else:
            facts[key] += value
    for key, row in orders.items():
        q, x = Decimal(row['quantity']), Decimal(row['executed_qty'])
        if (not q.is_finite() or not x.is_finite() or q <= 0 or not 0 <= x <= q
                or x != facts[key] or (row['status']=='FILLED' and x != q)):
            issues[key].add('incomplete_facts')
        if row['side'] not in ('BUY','SELL'):
            issues[key].add('side')
        active = markers.get('grid_active_chain:'+key)
        paused = 'grid_paused_pair:'+key in markers
        if active is not None and (active != str(row['epoch_id']) or not paused or row['role']!='REVERSE'):
            issues[key].add('ambiguous_chain')
        if paused and active is None:
            issues[key].add('pause_origin_unproven')
    for prefix in ('grid_active_chain:', 'grid_paused_pair:'):
        for tag in markers:
            if tag.startswith(prefix) and tag[len(prefix):] not in orders:
                issues[tag[len(prefix):]].add('orphan_marker')
    for pair in db.execute('SELECT * FROM pair'):
        key, dest = pair['source_client_order_id'], pair['reverse_client_order_id']
        a, b = orders.get(key), orders.get(dest)
        amount = Decimal(pair['quantity'])
        if (not a or not b or key == dest or dest in linked or b['role']!='REVERSE'
                or a['role'] not in ('ENTRY','REVERSE') or a['side']==b['side']
                or not a['epoch_id']==pair['epoch_id']==b['epoch_id']
                or not amount.is_finite() or amount <= 0 or amount != Decimal(b['quantity'])):
            issues[key].add('bad_link')
            issues[dest].add('bad_link')
            continue
        linked.add(dest)
        children[key].append(dest)
        consumed[key] += facts[dest]
        # A locally denied reverse must never consume or reserve its source.
        # Keep an explicit compatibility blocker for readers lacking this state.
        if b['status']=='REJECTED':
            issues[dest].add('denial_requires_compatible_reader')
        elif b['status'] not in done:
            reserved[key] += amount-facts[dest]
    for key,row in orders.items():
        if row['role']=='REVERSE' and key not in linked:
            issues[key].add('unlinked_reverse')
        if consumed[key]+reserved[key] > facts[key]:
            issues[key].add('overallocated')
    report = {}
    for key in sorted(set(orders)|set(issues)):
        row = orders.get(key)
        if row and row['role'] not in ('REVERSE','ENTRY') and not issues[key]:
            continue
        reasons = set(issues[key])
        if any(issues[child] for child in children[key]):
            reasons.add('downstream_unproven')
        value = None if reasons else facts[key]-consumed[key]-reserved[key]
        if row and row['status'] not in done:
            reasons.add('in_flight')
        if reserved[key]:
            reasons.add('reserved')
        if value:
            reasons.add('residual')
        report[key] = dict(filled=facts[key], consumed=consumed[key], reserved=reserved[key],
                           remaining=value, blocked=bool(reasons), reasons=sorted(reasons))
    from .settlement import terminal_sources
    for epoch in {r['epoch_id'] for r in orders.values() if r['role']=='EXIT'}:
        proof = terminal_sources(db, epoch)
        if proof and all(report[k]['reasons']==['residual'] for k in proof):
            for key, reason in proof.items():
                item = report[key]
                tag = 'settled_by_exit' if reason=='exit' else 'retired_after_closed_cycle'
                item[tag] = item['remaining']
                item.update(remaining=Decimal(0), blocked=False, reasons=[])
    return report


def scan_obligations(path):
    """Read an isolated journal snapshot. Missing proof is never a zero balance."""
    with closing(sqlite3.connect(Path(path).resolve(strict=True).as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return _scan(db)
