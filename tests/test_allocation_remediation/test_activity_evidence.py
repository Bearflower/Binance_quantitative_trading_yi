"""Entry activity must be a signed identity + economic entry, never a reserve count."""
from datetime import datetime, timezone
import asyncio
import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from ai_tuner.allocation.activity_evidence import (
    collect_entry_activity, project_activity_evidence, read_activity_evidence,
)
from shared.database import DatabaseManager, SQLInjectionError
from shared.readonly_client import ReadOnlyBinanceClient


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def observation(client='old', order=10, executed='2', position_side='LONG', side='BUY'):
    raw = dict(clientOrderId=client, orderId=order, symbol='AAAUSDT', side=side,
               status='PARTIALLY_FILLED', origQty='3', executedQty=executed,
               positionSide=position_side, reduceOnly=False)
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(id=1, account_id='default', client_order_id=client, symbol='AAAUSDT',
                order_id=str(order), outcome='ok', raw_payload=raw, payload_sha256=digest,
                side=side, status=raw['status'], orig_qty='3', executed_qty=executed,
                observed_at=stamp(400), credential_fingerprint='a' * 64,
                source='signed_pm_get_order_v1')


def reservation(client='old', strategy='hrs', **kw):
    return dict(client_order_id=client, account_id='default', symbol='AAAUSDT',
                strategy_id=strategy, state='released', created_at=stamp(1), **kw)


def fill(trade_id=1, time_ms=200, **kw):
    return dict(account_id='default', symbol='AAAUSDT', trade_id=trade_id, order_id=10,
                side='BUY', qty='2', trade_time_utc=stamp(time_ms), **kw)


def project(reservations=None, observations=None, fills=None, facts=(), cursors=()):
    return project_activity_evidence(reservations or [], observations or [], fills or [],
                                     cursors, facts, 'default', 100, 300, ['hrs'])['hrs']



@pytest.mark.parametrize('key,expected_gap', [
    (('default', 'AAAUSDT', '1', '10', 200), False),
    (('grid', 'AAAUSDT', '1', '10', 200), True),
    (('default', 'AAAUSDT', '1', '11', 200), True),
    (('default', 'AAAUSDT', '1', '10', 201), True),
])
def test_signed_reduction_resolves_only_exact_fill_without_certifying_window(key, expected_gap):
    row = project_activity_evidence([], [], [fill()], [], [], 'default', 100, 300, ['hrs'],
                                    verified_reductions={key})['hrs']
    assert ('unowned_fill_in_window' in row['reasons']) is expected_gap
    assert 'missing_protocol_cutover' in row['reasons']
    assert row['owned_entry_fills'] is None
    assert row['coverage_complete'] is False


@pytest.mark.parametrize('quantity,observed_qty,expected_gap', [
    ('3', '2', False), ('4', '2', True), ('3', '1', True),
])
def test_other_strategy_order_requires_exact_execution_before_excluding_it(quantity, observed_qty, expected_gap):
    row = project([reservation(strategy='btc_eth_aggressive', quantity=quantity)],
                  [observation(executed=observed_qty)], [fill()])
    assert ('unowned_fill_in_window' in row['reasons']) is expected_gap
    assert 'missing_protocol_cutover' in row['reasons']
    assert row['owned_entry_fills'] is None


@pytest.mark.parametrize('key,expected', [
    (('default', 'hrs', 'AAAUSDT', '1', '10', 200), 1),
    (('default', 'btc_eth_aggressive', 'AAAUSDT', '1', '10', 200), None),
    (('default', 'hrs', 'AAAUSDT', '1', '10', 201), None),
])
def test_exact_closed_lot_proves_one_way_entry_without_certifying_window(key, expected):
    row = project_activity_evidence([reservation()], [observation(position_side='BOTH')], [fill()],
                                    [], [], 'default', 100, 300, ['hrs'], verified_openings={key})['hrs']
    assert row['owned_entry_fills'] == expected
    assert row['coverage_complete'] is False
    assert 'missing_protocol_cutover' in row['reasons']


def test_missing_orders_are_unknown_even_for_released_reservations():
    row = project([reservation()])
    assert row['owned_entry_fills'] is None
    assert not row['coverage_complete']
    assert 'order_observation_missing' in row['reasons']
    assert 'missing_protocol_cutover' in row['reasons']


def test_cross_month_released_partial_fill_is_a_positive_subset_and_deduplicated():
    f = fill()
    row = project([reservation()], [observation()], [f, dict(f)])
    assert row['owned_entry_fills'] == 1
    assert not row['coverage_complete']
    assert 'missing_protocol_cutover' in row['reasons']
    assert row['account_id'] == 'default'
    assert row['start_ms'] == 100 and row['end_ms'] == 300


@pytest.mark.parametrize('change,reason', [
    ({'executed_qty': '3'}, 'invalid_order_observation'),
    ({'account_id': 'grid'}, 'order_observation_missing'),
    ({'payload_sha256': 'bad'}, 'invalid_order_observation'),
])
def test_observation_cannot_override_signed_identity_or_quantity(change, reason):
    row = project([reservation()], [dict(observation(), **change)], [fill()])
    assert row['owned_entry_fills'] is None
    assert reason in row['reasons']


def test_same_client_mapping_to_two_orders_is_rejected():
    a, b = observation(), observation(order=11)
    b['id'] = 2
    row = project([reservation()], [a, b], [fill()])
    assert row['owned_entry_fills'] is None
    assert 'order_identity_conflict' in row['reasons']


def test_one_way_order_without_flat_replay_is_unknown_not_entry():
    row = project([reservation()], [observation(position_side='BOTH')], [fill()])
    assert row['owned_entry_fills'] is None
    assert 'entry_role_unverified' in row['reasons']


def test_fill_quantity_mismatch_is_not_positive_evidence():
    row = project([reservation()], [observation(executed='1')], [fill()])
    assert row['owned_entry_fills'] is None
    assert 'order_fill_quantity_mismatch' in row['reasons']


def test_fill_outside_requested_month_does_not_count():
    row = project([reservation()], [observation()], [fill(time_ms=99)])
    assert row['owned_entry_fills'] is None  # absent protocol cannot establish zero


def test_conflicting_duplicate_fill_and_reservation_owner_are_unknown():
    bad = dict(fill(), qty='1')
    row = project([reservation(), reservation(strategy='btc_eth')], [observation()], [fill(), bad])
    assert row['owned_entry_fills'] is None
    assert 'intent_owner_conflict' in row['reasons']
    assert 'fill_identity_conflict' in row['reasons']


class DB:
    def __init__(self, reservations):
        self.reservations = reservations
        self.execute = AsyncMock()
        self.queries = []

    async def fetch_all(self, sql, *args):
        self.queries.append((sql, args))
        if 'FROM trading.entry_risk_reservation' in sql:
            return self.reservations
        return []


def client():
    exchange = ReadOnlyBinanceClient('test-public-key', 'test-secret')
    exchange.entry_activity_account_id = 'default'
    exchange.get_order_by_client_id = AsyncMock(return_value=observation()['raw_payload'])
    return exchange


@pytest.mark.asyncio
async def test_collector_reads_old_released_orders_appends_and_never_rewrites():
    db, exchange = DB([reservation()]), client()
    result = await collect_entry_activity(db, exchange, 'default', max_requests=3)
    assert result['observed'] == 1
    exchange.get_order_by_client_id.assert_awaited_once_with('AAAUSDT', 'old')
    assert all('UPDATE ' not in c.args[0] and 'DELETE ' not in c.args[0]
               for c in db.execute.await_args_list)
    assert any('entry_order_observation' in c.args[0] for c in db.execute.await_args_list)
    assert not any("state<>" in q or "created_at>=" in q for q, _ in db.queries)
    assert not result['protocol_complete']


@pytest.mark.asyncio
@pytest.mark.parametrize('response,reason', [(None, 'order_not_found'), ({'code': -2013}, 'order_not_found'), ({}, 'invalid_order_response')])
async def test_collector_records_lookup_gaps_instead_of_zero(response, reason):
    db, exchange = DB([reservation()]), client()
    exchange.get_order_by_client_id.return_value = response
    row = await collect_entry_activity(db, exchange, 'default')
    assert row['gaps'] == {reason: 1}
    assert row['observed'] == 0


@pytest.mark.asyncio
async def test_collector_timeout_is_safe_and_does_not_persist_exception_secret():
    db, exchange = DB([reservation()]), client()
    exchange.get_order_by_client_id.side_effect = TimeoutError('apiKey=SECRET')
    row = await collect_entry_activity(db, exchange, 'default')
    assert row['gaps'] == {'order_lookup_timeout': 1}
    assert 'SECRET' not in repr(db.execute.await_args_list)


@pytest.mark.asyncio
async def test_collector_rejects_unbound_account_before_network():
    db, exchange = DB([reservation()]), client()
    exchange.entry_activity_account_id = 'grid'
    with pytest.raises(ValueError, match='account binding'):
        await collect_entry_activity(db, exchange, 'default')
    exchange.get_order_by_client_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_collector_request_cap_records_incomplete_batch():
    db, exchange = DB([reservation(), reservation('second')]), client()
    result = await collect_entry_activity(db, exchange, 'default', max_requests=1)
    assert result['remaining'] == 1
    assert result['gaps']['request_budget_exhausted'] == 1
    assert not result['batch_complete']


@pytest.mark.asyncio
async def test_reader_failure_has_unknown_activity():
    db = DB([])
    db.fetch_all = AsyncMock(side_effect=RuntimeError('secret connection string'))
    result = (await read_activity_evidence(db, 'default', 100, 300, ['hrs']))['hrs']
    assert result['owned_entry_fills'] is None
    assert result['reasons'] == ['activity_source_unavailable']


def test_protocol_declaration_alone_does_not_establish_zero():
    facts = [dict(id=1, account_id='default', kind='capture_boundary', observed_at=stamp(50), payload={}),
             dict(id=2, account_id='default', kind='protocol_window', created_by='migration_admin',
                  payload=dict(capture_boundary_id=1, start_ms=50, end_ms=300, strategy_ids=['hrs'],
                               all_entry_paths_before_submit=True, source_id='reviewed-code', reviewed_by='operator', symbols=['AAAUSDT'], symbol_universe_complete=True))]
    row = project(facts=facts)
    assert row['owned_entry_fills'] is None
    assert 'collection_watermark_missing' in row['reasons']


def test_signed_order_geometry_direction_conflict_is_not_an_entry():
    row = project([reservation(geometry={'direction': 'SHORT'})], [observation()], [fill()])
    assert row['owned_entry_fills'] is None
    assert 'intent_order_direction_conflict' in row['reasons']


@pytest.mark.asyncio
async def test_deleted_intent_remains_a_collection_candidate():
    db, exchange = DB([]), client()
    original_fetch = db.fetch_all
    async def fetch(sql, *args):
        if 'FROM trading.entry_activity_source_fact' in sql:
            return [dict(account_id='default', kind='intent', id=1, payload=reservation())]
        return await original_fetch(sql, *args)
    db.fetch_all = fetch
    await collect_entry_activity(db, exchange, 'default')
    exchange.get_order_by_client_id.assert_awaited_once_with('AAAUSDT', 'old')


@pytest.mark.asyncio
async def test_collector_rejects_exchange_response_for_different_client():
    db, exchange = DB([reservation()]), client()
    exchange.get_order_by_client_id.return_value = observation(client='other')['raw_payload']
    result = await collect_entry_activity(db, exchange, 'default')
    assert result['observed'] == 0
    assert result['gaps'] == {'invalid_order_response': 1}


def protocol_facts():
    return [dict(id=1, account_id='default', kind='capture_boundary', observed_at=stamp(50), payload={}),
            dict(id=2, account_id='default', kind='protocol_window', created_by='migration_admin',
                 payload=dict(capture_boundary_id=1, start_ms=50, end_ms=300, strategy_ids=['hrs'],
                              all_entry_paths_before_submit=True, source_id='reviewed-code', reviewed_by='operator', symbols=['AAAUSDT'], symbol_universe_complete=True))]


def batch(clients, fact_id=3):
    return dict(id=fact_id, account_id='default', kind='collection_batch', payload=dict(
        source='signed_pm_get_order_v1', finished_ms=400, credential_fingerprint='a'*64,
        succeeded_client_order_ids=clients, candidate_count=len(clients),
        candidate_sha256=hashlib.sha256(json.dumps(sorted(clients), separators=(',', ':')).encode()).hexdigest(),
        batch_complete=False, remaining=20, gaps={'request_budget_exhausted': 20}))


def terminal(ob, time_ms=400):
    ob = dict(ob)
    ob['status'] = 'CANCELED'
    ob['raw_payload'] = dict(ob['raw_payload'], status='CANCELED')
    ob['payload_sha256'] = hashlib.sha256(json.dumps(ob['raw_payload'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    ob['observed_at'] = stamp(time_ms)
    return ob


def cursor():
    return dict(account_id='default', source='userTrades', symbol='AAAUSDT',
                window_start_ms=100, covered_until_ms=300, page_complete=True, request_status='ok')


def test_later_success_supersedes_transient_lookup_failure():
    failure = dict(observation(), id=1, outcome='order_lookup_timeout', observed_at=stamp(250))
    success = terminal(dict(observation(), id=2))
    row = project([reservation()], [failure, success], [fill()],
                  protocol_facts() + [batch(['old'])], [cursor()])
    assert row['owned_entry_fills'] == 1
    assert row['coverage_complete'], row


def test_disjoint_partial_collection_batches_form_complete_watermark():
    second = observation(client='second', order=11, executed='0')
    second = terminal(dict(second, id=2))
    row = project([reservation(), reservation('second')], [terminal(observation()), second], [fill()],
                  protocol_facts() + [batch(['old']), batch(['second'], 4)], [cursor()])
    assert row['coverage_complete'], row


def test_terminal_historical_order_missing_old_fills_does_not_block_new_month():
    old = terminal(observation(executed='1'), time_ms=90)
    row = project([reservation()], [old], [], protocol_facts() + [batch(['old'])], [cursor()])
    assert row['coverage_complete'], row
    assert row['owned_entry_fills'] == 0


def test_unowned_fills_prevent_empty_protocol_from_claiming_zero():
    row = project([], [], [fill()], protocol_facts() + [batch([])], [cursor()])
    assert row['owned_entry_fills'] is None
    assert 'unowned_fill_in_window' in row['reasons']


@pytest.mark.asyncio
async def test_collector_summary_identifies_account_and_fresh_invocation():
    db, exchange = DB([]), client()
    row = await collect_entry_activity(db, exchange, 'default')
    assert row['account_id'] == 'default'
    assert row['finished_ms'] >= row['started_ms'] > 0
    assert row['source'] == 'signed_pm_get_order_v1'
    assert row['batch_id']


# Opt-in integration uses only the dedicated local entry_activity_tests database.
import os
from pathlib import Path
from urllib.parse import urlsplit
import asyncpg
import pytest_asyncio

DSN = os.environ.get('ENTRY_ACTIVITY_TEST_DSN', '')
if DSN:
    parsed = urlsplit(DSN)
    if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or parsed.path != '/entry_activity_tests':
        raise ValueError('Only isolated local entry_activity_tests is permitted')
MIGRATION = Path(__file__).parents[2] / 'database/postgres/migrations/2026-11-17-entry-activity.sql'


@pytest_asyncio.fixture
async def pg_activity():
    if not DSN:
        pytest.skip('Set ENTRY_ACTIVITY_TEST_DSN to isolated local entry_activity_tests')
    conn = await asyncpg.connect(DSN)
    await conn.execute('''DROP SCHEMA IF EXISTS trading CASCADE; CREATE SCHEMA trading;
      CREATE TABLE trading.entry_risk_reservation(client_order_id text PRIMARY KEY,account_id text,
         strategy_id text,symbol text,quantity numeric,geometry jsonb,state text,created_at timestamptz DEFAULT now());
      CREATE TABLE trading.execution_fact_fill(account_id text,symbol text,trade_id bigint,order_id bigint,
         side text,qty numeric,trade_time_utc timestamptz);
      CREATE TABLE trading.execution_fact_cursor(account_id text,source text,symbol text,window_start_ms bigint,
         covered_until_ms bigint,page_complete bool,request_status text);
      DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='trading_user') THEN
         CREATE ROLE trading_user NOSUPERUSER NOLOGIN; END IF; END $$;
      GRANT SELECT,INSERT,UPDATE,DELETE ON trading.entry_risk_reservation TO trading_user;
      GRANT SELECT ON trading.execution_fact_fill,trading.execution_fact_cursor TO trading_user;
      INSERT INTO trading.entry_risk_reservation VALUES('old','default','hrs','AAAUSDT',3,'{}','released',now());''')
    try:
        yield conn
    finally:
        if conn.is_in_transaction():
            await conn.execute('ROLLBACK')
        await conn.execute('RESET ROLE')
        await conn.close()


class PGWrapper:
    def __init__(self, conn):
        self.conn = conn

    async def fetch_all(self, sql, *args):
        return [dict(row) for row in await self.conn.fetch(sql, *args)]

    async def execute(self, sql, *args):
        return await self.conn.execute(sql, *args)


@pytest.mark.asyncio
async def test_postgres_idempotent_capture_privileges_and_append_only_observations(pg_activity):
    conn = pg_activity
    await conn.execute(MIGRATION.read_text())
    await conn.execute(MIGRATION.read_text())
    assert await conn.fetchval("SELECT count(*) FROM trading.entry_activity_source_fact WHERE kind='capture_boundary'") == 1
    await conn.execute('SET ROLE trading_user')
    await conn.execute("INSERT INTO trading.entry_risk_reservation VALUES('fresh','default','hrs','AAAUSDT',3,'{}','reserved',now())")
    await conn.execute("UPDATE trading.entry_risk_reservation SET state='submitting' WHERE client_order_id='fresh'")
    assert await conn.fetchval("SELECT count(*) FROM trading.entry_activity_source_fact WHERE kind='intent'") == 1
    with pytest.raises(asyncpg.RaiseError, match='immutable'):
        await conn.execute("UPDATE trading.entry_risk_reservation SET strategy_id='btc_eth' WHERE client_order_id='fresh'")
    with pytest.raises(asyncpg.RaiseError, match='Administrator'):
        await conn.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES('default','protocol_window','{}')")
    exchange = client()
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(client=cid, order=10 if cid=='old' else 11)['raw_payload']
    result = await collect_entry_activity(PGWrapper(conn), exchange, 'default')
    assert result['observed'] == 2
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_order_observation') == 2
    for table in ('entry_order_observation', 'entry_activity_source_fact'):
        for operation in ('DELETE FROM', 'TRUNCATE'):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(f'{operation} trading.{table}')
    await conn.execute('RESET ROLE')
    for table in ('entry_order_observation', 'entry_activity_source_fact'):
        for operation in ('DELETE FROM', 'TRUNCATE'):
            with pytest.raises(asyncpg.RaiseError, match='append-only'):
                await conn.execute(f'{operation} trading.{table}')
    # Signed identity cannot be rebound by a later collector, including concurrent sources.
    with pytest.raises(asyncpg.RaiseError, match='identity conflict'):
        await conn.execute("""INSERT INTO trading.entry_order_observation(account_id,client_order_id,symbol,order_id,
           side,status,orig_qty,executed_qty,outcome,raw_payload,payload_sha256,credential_fingerprint,source,batch_id)
           SELECT account_id,client_order_id,symbol,'99',side,status,orig_qty,executed_qty,outcome,
             jsonb_set(raw_payload,'{orderId}','99'),payload_sha256,credential_fingerprint,source,batch_id
           FROM trading.entry_order_observation WHERE client_order_id='old'""")


@pytest.mark.asyncio
async def test_postgres_capture_continuity_cannot_be_reinstalled_as_old_history(pg_activity):
    await pg_activity.execute(MIGRATION.read_text())
    await pg_activity.execute('ALTER TABLE trading.entry_risk_reservation DISABLE TRIGGER entry_activity_capture_intent')
    result = (await read_activity_evidence(PGWrapper(pg_activity), 'default', 100, 300, ['hrs']))['hrs']
    assert not result['coverage_complete']
    assert result['owned_entry_fills'] is None
    assert result['reasons'] == ['activity_audit_unhealthy']
    with pytest.raises(asyncpg.RaiseError, match='continuity'):
        await pg_activity.execute(MIGRATION.read_text())


@pytest.mark.asyncio
async def test_collector_reuses_verified_terminal_orders_without_spending_requests():
    db, exchange = DB([reservation(), reservation('new')]), client()
    original_fetch = db.fetch_all
    async def fetch(sql, *args):
        if sql.startswith('SELECT * FROM trading.entry_order_observation'):
            return [terminal(observation())]
        return await original_fetch(sql, *args)
    db.fetch_all = fetch
    exchange.get_order_by_client_id.return_value = observation(client='new', order=11)['raw_payload']
    result = await collect_entry_activity(db, exchange, 'default', max_requests=1)
    exchange.get_order_by_client_id.assert_awaited_once_with('AAAUSDT', 'new')
    assert result['remaining'] == 0
    assert result['batch_complete']
    assert set(result['succeeded_client_order_ids']) == {'old', 'new'}


@pytest.mark.asyncio
async def test_postgres_repeatable_read_cannot_bypass_concurrent_identity_guard(pg_activity):
    await pg_activity.execute(MIGRATION.read_text())
    async with pg_activity.transaction(isolation='repeatable_read'):
        with pytest.raises(asyncpg.RaiseError, match='read committed'):
            await collect_entry_activity(PGWrapper(pg_activity), client(), 'default')


def test_old_terminal_signed_before_window_needs_no_new_exchange_lookup():
    old_batch = batch(['old'])
    old_batch['payload']['finished_ms'] = 90
    current_batch = batch([], 4)
    row = project([reservation()], [terminal(observation(executed='1'), 90)], [],
                  protocol_facts() + [old_batch, current_batch], [cursor()])
    assert row['coverage_complete'], row
    assert row['owned_entry_fills'] == 0


def test_protocol_without_symbol_universe_or_all_symbol_cursors_cannot_prove_zero():
    facts = protocol_facts()
    facts[-1]['payload']['symbols'] = ['AAAUSDT', 'BBBUSDT']
    row = project([], [], [], facts + [batch([])], [cursor()])
    assert not row['coverage_complete']
    assert row['owned_entry_fills'] is None
    assert 'user_trades_coverage_incomplete' in row['reasons']


def test_protocol_incomplete_symbol_interval_cannot_borrow_adjacent_universe():
    boundary, first = protocol_facts()
    first['payload']['end_ms'] = 200
    second = dict(first, id=4, payload=dict(first['payload'], start_ms=200, end_ms=300,
                                             symbol_universe_complete=False))
    row = project(facts=[boundary, first, second, batch([])], cursors=[cursor()])
    assert not row['coverage_complete']
    assert row['owned_entry_fills'] is None
    assert 'entry_symbol_universe_missing' in row['reasons']


def test_protocol_requires_cursors_only_during_each_certified_symbol_interval():
    boundary, first = protocol_facts()
    first['payload']['end_ms'] = 200
    second = dict(first, id=4, payload=dict(first['payload'], start_ms=200, end_ms=300,
                                             symbols=['BBBUSDT']))
    cursors = [dict(cursor(), covered_until_ms=200),
               dict(cursor(), symbol='BBBUSDT', window_start_ms=200)]
    row = project(facts=[boundary, first, second, batch([])], cursors=cursors)
    assert row['coverage_complete']
    assert row['owned_entry_fills'] == 0


def test_postgres_json_timestamp_with_trimmed_microseconds_keeps_positive_fill():
    legacy = reservation()
    legacy['created_at'] = '1970-01-01T00:00:00.00123+00:00'
    fact = dict(id=9, account_id='default', kind='legacy_intent', payload=json.dumps(legacy))
    row = project([], [observation()], [fill()], [fact])
    assert row['owned_entry_fills'] == 1


@pytest.mark.asyncio
async def test_flat_anchor_collects_only_explicit_unique_zero_with_exchange_bounds():
    from ai_tuner.allocation.activity_evidence import collect_flat_anchors

    db, exchange = DB([]), client()
    exchange._request = AsyncMock(side_effect=[{'serverTime': 100}, {'serverTime': 120}])
    exchange.get_position = AsyncMock(return_value=[
        {'symbol': 'AAAUSDT', 'positionSide': 'BOTH', 'positionAmt': '0'},
        {'symbol': 'BBBUSDT', 'positionSide': 'BOTH', 'positionAmt': '0'},
        {'symbol': 'BBBUSDT', 'positionSide': 'LONG', 'positionAmt': '1'},
    ])
    assert await collect_flat_anchors(db, exchange, 'default') == 1
    fact = json.loads(db.execute.await_args.args[3])
    assert (fact['symbol'], fact['at_ms'], fact['read_until_ms']) == ('AAAUSDT', 100, 120)


def test_flat_observation_cannot_anchor_trade_during_signed_read():
    raw = dict(symbol='AAAUSDT', positionSide='BOTH', positionAmt='0')
    flat = dict(id=10, account_id='default', kind='flat_position', payload=dict(
        symbol='AAAUSDT', at_ms=101, read_until_ms=210, source='signed_pm_position_risk_v1',
        raw_payload=raw, credential_fingerprint='a'*64,
        payload_sha256=hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(',', ':')).encode()).hexdigest()))
    obs = observation(position_side='BOTH')
    assert project([reservation()], [obs], [fill()], [flat], [cursor()])['owned_entry_fills'] is None
    flat['payload']['read_until_ms'] = 180
    assert project([reservation()], [obs], [fill()], [flat], [cursor()])['owned_entry_fills'] == 1


@pytest.mark.asyncio
async def test_flat_absence_needs_both_signed_inventories_and_one_way_mode():
    from ai_tuner.allocation.activity_evidence import collect_flat_anchors

    db, exchange = DB([reservation()]), client()
    exchange._request = AsyncMock(side_effect=[
        {'serverTime': 100}, {'dualSidePosition': False}, {'serverTime': 120}])
    exchange.get_position = AsyncMock(return_value=[])
    exchange.get_um_account_positions = AsyncMock(return_value=[{'symbol': 'AAAUSDT'}])
    assert await collect_flat_anchors(db, exchange, 'default') == 0

    exchange._request.side_effect = [
        {'serverTime': 130}, {'dualSidePosition': False}, {'serverTime': 150}]
    exchange.get_um_account_positions.return_value = []
    assert await collect_flat_anchors(db, exchange, 'default') == 1
    assert json.loads(db.execute.await_args.args[3])['source'] == 'signed_pm_dual_inventory_v1'


def test_reports_unique_filled_orders_separately_from_trade_fill_count():
    obs = observation()
    row = project([reservation()], [obs], [dict(fill(), qty='1'), dict(fill(trade_id=2), qty='1')])
    assert row['owned_entry_fills'] == 2
    assert row['verified_filled_entry_orders'] == 1


def test_order_seen_under_another_strategy_cannot_verify_one_strategy_subset():
    obs = observation()
    conflicting = observation(client='other')
    row = project([reservation(), reservation(client='other', strategy='btc_eth_aggressive')],
                  [obs, conflicting], [fill()])
    assert row['owned_entry_fills'] is None
    assert 'order_owner_conflict' in row['reasons']


@pytest.mark.asyncio
async def test_postgres_lot_budget_accepts_only_contiguous_ordered_reductions(pg_activity):
    from ai_tuner.monitor.reduced_trial import _COVERED_RESERVATIONS_SQL

    conn = pg_activity
    await conn.execute('ALTER TABLE trading.entry_risk_reservation ADD COLUMN margin numeric')
    await conn.execute(MIGRATION.read_text())
    await conn.execute("""
        INSERT INTO trading.entry_risk_reservation
        (client_order_id,account_id,strategy_id,symbol,quantity,geometry,state,created_at,margin)
        VALUES('live','default','hrs','AAAUSDT',2,'{}','submitting',to_timestamp(1),7);
        INSERT INTO trading.execution_fact_fill VALUES
        ('default','AAAUSDT',1,10,'BUY',2,to_timestamp(2));
        INSERT INTO trading.execution_fact_cursor VALUES
        ('default','userTrades','AAAUSDT',1000,2100,true,'ok'),
        ('default','userTrades','AAAUSDT',2100,3000,true,'ok');
    """)
    signed = dict(observation(client='live')['raw_payload'], status='FILLED',
                  origQty='2', positionSide='BOTH')
    # Insert the precise signed order observation without a network request.
    await conn.execute('SET ROLE trading_user')
    args = ('default', 'hrs', ['AAAUSDT'], 3000)
    from ai_tuner.allocation.activity_evidence import _INSERT_ORDER, _digest
    await conn.execute(_INSERT_ORDER, 'default', 'live', 'AAAUSDT', '10', 'BUY', 'FILLED',
                       2, 2, 'ok', json.dumps(signed), _digest(signed),
                       'a'*64, 'signed_pm_get_order_v1', 'budget-test-batch')
    row = await conn.fetchrow(_COVERED_RESERVATIONS_SQL, *args)
    assert row['cursor_complete'] and row['fill_qty'] == 2 and row['exit_qty'] == 0 and row['margin'] == 7
    await conn.execute('RESET ROLE')
    await conn.execute("""INSERT INTO trading.execution_fact_fill VALUES
        ('default','AAAUSDT',2,20,'SELL',1,to_timestamp(2.5))""")
    reduced = await conn.fetchrow(_COVERED_RESERVATIONS_SQL, *args)
    assert reduced['cursor_complete'] and reduced['fill_qty'] == 2 and reduced['exit_qty'] == 1
    await conn.execute("UPDATE trading.execution_fact_cursor SET window_start_ms=2101 WHERE window_start_ms=2100")
    assert not (await conn.fetchrow(_COVERED_RESERVATIONS_SQL, *args))['cursor_complete']
    await conn.execute("UPDATE trading.execution_fact_fill SET trade_time_utc=to_timestamp(2) WHERE trade_id=2")
    assert (await conn.fetchrow(_COVERED_RESERVATIONS_SQL, *args))['fill_qty'] is None
    await conn.execute("""UPDATE trading.execution_fact_fill
        SET trade_time_utc=to_timestamp(2.5), order_id=NULL WHERE trade_id=2""")
    assert (await conn.fetchrow(_COVERED_RESERVATIONS_SQL, *args))['fill_qty'] is None


def test_overlapping_protocol_declarations_require_coverage_for_both_universes():
    boundary, first = protocol_facts()
    second = dict(first, id=4, payload=dict(first['payload'], symbols=['BBBUSDT']))
    row = project([], [], [], [boundary, first, second, batch([])], [cursor()])
    assert not row['coverage_complete']
    assert row['owned_entry_fills'] is None
    assert 'user_trades_coverage_incomplete' in row['reasons']


def test_explicit_order_identity_conflict_excludes_old_positive_observation():
    old = observation()
    later = dict(old, id=2, outcome='order_identity_conflict', observed_at=stamp(450))
    row = project([reservation()], [old, later], [fill()])
    assert row['owned_entry_fills'] is None
    assert row['verified_filled_entry_orders'] is None
    assert 'order_identity_conflict' in row['reasons']


@pytest.mark.parametrize('defect', [None, 'raw_negative_missing', 'submitting', 'legacy', 'no_protocol', 'wrong_id'])
def test_released_without_submitting_has_a_separate_terminal_proof(defect):
    r = dict(reservation(), quantity='3', created_at=stamp(110), revision=7)
    state = dict(id=60, account_id='default', kind='intent', observed_at=stamp(120),
                 created_by='trading_migration_admin', payload=dict(r, state='reserved'))
    released = dict(state, id=61, kind='intent_state', observed_at=stamp(350), payload=r)
    negative = dict(observation(), order_id=None, raw_payload={}, observed_at=stamp(370),
                    payload_sha256=hashlib.sha256(b'{}').hexdigest(), outcome='order_not_found')
    events, replies = [state, released], [negative]
    facts = protocol_facts()
    facts[-1]['payload']['policy_revision'] = 7
    if defect == 'raw_negative_missing':
        replies = []
    elif defect == 'submitting':
        events.insert(1, dict(state, kind='intent_state', observed_at=stamp(180),
                              payload=dict(r, state='submitting')))
    elif defect == 'legacy':
        state['kind']='legacy_intent'
    elif defect == 'no_protocol':
        facts = facts[:1]
    elif defect == 'wrong_id':
        released['payload']=dict(r, revision=6)
    row = project([r], replies, [], facts + events + [batch([])], [cursor()])
    assert row['coverage_complete'] is (defect is None)
    assert row['owned_entry_fills'] == (0 if defect is None else None)


def test_signed_other_strategy_order_cannot_count_as_current_strategy_open():
    key = ('default', 'AAAUSDT', '1', '10', 200)
    rows = project_activity_evidence([], [], [fill()], [cursor()], protocol_facts()+[batch([])],
                                     'default', 100, 300, ['hrs','new_coin'],
                                     verified_execution_owners={(*key, 'new_coin')})
    assert rows['hrs']['coverage_complete'] and rows['hrs']['owned_entry_fills']==0
    assert rows['new_coin']['owned_entry_fills'] is None
    assert 'owned_fill_without_entry_intent' in rows['new_coin']['reasons']


@pytest.mark.asyncio
async def test_pg_classic_orders_keep_strategy_and_pm_provenance(pg_activity, monkeypatch):
    conn = pg_activity
    await conn.execute(MIGRATION.read_text())
    await conn.execute((MIGRATION.parent / '2026-11-25-classic-entry-observation.sql').read_text())
    await conn.execute("SET ROLE trading_user")
    exchange = client()
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(client=cid)["raw_payload"]
    first = await collect_entry_activity(PGWrapper(conn), exchange, 'default')
    assert first["observed"] == 1
    cutover = await conn.fetchval("SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint")
    monkeypatch.setenv("BINANCE_CLASSIC_CUTOVER_MS", str(cutover))
    classic = ReadOnlyBinanceClient("key", "secret", use_unified_account=False)
    classic.entry_activity_account_id = "default"
    strategies = ["btc_eth", "btc_eth_aggressive", "hrs"]
    for strategy in strategies:
        await conn.execute("""INSERT INTO trading.entry_risk_reservation
          VALUES($1,'default',$1,'AAAUSDT',3,'{}','reserved',clock_timestamp())""", strategy)
    classic.get_order_by_client_id = AsyncMock(side_effect=lambda symbol, cid:
        observation(client=cid, order=20 + strategies.index(cid))["raw_payload"])
    result = await collect_entry_activity(PGWrapper(conn), classic, 'default')
    assert result['observed'] == 3 and not result['gaps']
    rows = await conn.fetch("""SELECT r.strategy_id,o.source,o.order_id FROM trading.entry_order_observation o
        JOIN trading.entry_risk_reservation r USING (account_id,client_order_id) ORDER BY o.order_id""")
    assert [tuple(r) for r in rows] == [
        ("hrs", "signed_pm_get_order_v1", "10"),
        *[(s, "signed_classic_get_order_v1", str(20 + i)) for i, s in enumerate(strategies)],
    ]

@pytest.mark.parametrize('observed_ms,terminal_ms,expected_complete', [
    (90, None, True),
    (400, 90, True),
    (400, 100, False),
    (400, 200, False),
])
def test_inactive_old_symbol_needs_no_current_window_fill_cursor(
        observed_ms, terminal_ms, expected_complete):
    """Past terminal orders cannot expand today's reviewed entry universe."""
    intent = reservation()
    intent['symbol'] = 'OLDUSDT'
    order = terminal(observation(), observed_ms)
    order['symbol'] = 'OLDUSDT'
    order['raw_payload']['symbol'] = 'OLDUSDT'
    if terminal_ms is not None:
        order['raw_payload']['updateTime'] = terminal_ms
    order['payload_sha256'] = hashlib.sha256(json.dumps(
        order['raw_payload'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    row = project([intent], [order], [], protocol_facts() + [batch(['old'])], [cursor()])
    assert row['coverage_complete'] is expected_complete, row
    assert ('user_trades_coverage_incomplete' in row['reasons']) is not expected_complete
    assert row['owned_entry_fills'] == (0 if expected_complete else None)


def test_past_terminal_order_cannot_replace_missing_protocol():
    row = project([reservation()], [terminal(observation(), 90)], [],
                  [batch(['old'])], [])
    assert row['coverage_complete'] is False
    assert row['owned_entry_fills'] is None
    assert 'missing_protocol_cutover' in row['reasons']


@pytest.mark.asyncio
async def test_postgres_collector_fetches_only_ordered_account_intents(pg_activity):
    conn = pg_activity
    await conn.execute(MIGRATION.read_text())
    await conn.execute("""
        INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload)
        SELECT 'default','collection_boundary',jsonb_build_object('padding',repeat('x',8192))
        FROM generate_series(1,100)
    """)
    for account, kind, cid, symbol, inner in [
        ('other', 'intent', 'foreign', 'AAAUSDT', 'other'),
        ('default', 'intent', 'wrong-account', 'AAAUSDT', 'other'),
        ('default', 'legacy_intent', 'archive', 'AAAUSDT', 'default'),
        ('default', 'intent', 'archive', 'WRONG', 'default'),
        ('default', 'intent', 'fresh', 'AAAUSDT', 'default'),
    ]:
        payload = dict(reservation(cid), account_id=inner, symbol=symbol, created_at=stamp(1).isoformat())
        await conn.execute("""INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload)
                              VALUES($1,$2,$3::jsonb)""", account, kind, json.dumps(payload))
    await conn.execute("SET ROLE trading_user")
    fetched = []

    class RecordingDB(PGWrapper):
        async def fetch_all(self, sql, *args):
            rows = await super().fetch_all(sql, *args)
            if 'entry_activity_source_fact' in sql:
                fetched.extend(rows)
            return rows

    exchange = client()
    candidates = ['archive', 'fresh', 'old']
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(cid, 10 + candidates.index(cid))['raw_payload']
    result = await collect_entry_activity(RecordingDB(conn), exchange, 'default')
    assert len(fetched) == 5
    assert all(set(row) == {'account_id', 'kind', 'payload'} and row['account_id'] == 'default'
               for row in fetched)
    assert [json.loads(row['payload'])['client_order_id'] for row in fetched] == [
        'old', 'wrong-account', 'archive', 'archive', 'fresh']
    assert result['succeeded_client_order_ids'] == candidates
    assert result['batch_complete'] and not result['protocol_complete']
    assert result['observed'] == result['attempted'] == 3
    boundary, batch = await conn.fetch("""
        SELECT payload FROM trading.entry_activity_source_fact
        WHERE payload->>'batch_id'=$1 ORDER BY id
    """, result['batch_id'])
    assert json.loads(batch['payload']) == result
    for record in (json.loads(boundary['payload']), result):
        assert record['candidate_count'] == 3
        assert record['candidate_sha256'] == hashlib.sha256(b'["archive","fresh","old"]').hexdigest()


@pytest.mark.asyncio
async def test_collector_intent_query_failure_propagates_before_batch_or_requests():
    db, exchange = DB([]), client()
    db.fetch_all = AsyncMock(side_effect=[[], [], RuntimeError('intent query failed')])
    with pytest.raises(RuntimeError, match='intent query failed'):
        await collect_entry_activity(db, exchange, 'default')
    db.execute.assert_not_awaited()
    exchange.get_order_by_client_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_collector_latest_terminal_budget_order_and_all_successful_identities():
    db, exchange = DB([]), client()
    clients = ['unseen', 'bad-signature', 'failed', 'conflict', 'later', 'cached', 'tie']
    prior = [
        terminal(observation('failed'), 100),
        dict(observation('failed', 99), id=2, observed_at=stamp(200), outcome='order_not_found'),
        terminal(observation('bad-signature'), 100),
        dict(terminal(observation('bad-signature'), 200), id=2, payload_sha256='0' * 64),
        dict(observation('conflict', 11), observed_at=stamp(100)),
        dict(observation('conflict'), id=2, observed_at=stamp(200)),
        observation('later'),
        observation('cached'), dict(terminal(observation('cached')), id=2),
        terminal(observation('tie')), observation('tie'),
    ]
    archived = dict(reservation('unseen'), symbol='WRONG')
    db.fetch_all = AsyncMock(side_effect=[[reservation(cid) for cid in clients], prior,
                                         [dict(account_id='default', kind='intent', payload=archived)]])
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(cid)['raw_payload']
    result = await collect_entry_activity(db, exchange, 'default', max_requests=4)
    assert [c.args for c in exchange.get_order_by_client_id.await_args_list] == [
        ('AAAUSDT', cid) for cid in ('unseen', 'bad-signature', 'conflict', 'failed')]
    assert result['succeeded_client_order_ids'] == ['cached', 'tie', 'unseen', 'bad-signature', 'failed']
    assert result['gaps'] == {'order_identity_conflict': 1, 'request_budget_exhausted': 1}
    assert not result['batch_complete'] and not result['protocol_complete']


@pytest.mark.asyncio
async def test_collector_prior_client_comparisons_are_linear():
    class CountedClient(str):
        comparisons = 0
        __hash__ = str.__hash__

        def __eq__(self, other):
            CountedClient.comparisons += 1
            return super().__eq__(other)

    clients = [f'client-{i}' for i in range(64)]
    db, exchange = DB([]), client()
    prior = [observation(CountedClient(cid)) for cid in clients]
    db.fetch_all = AsyncMock(side_effect=[[reservation(cid) for cid in clients], prior, []])
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(cid)['raw_payload']
    result = await collect_entry_activity(db, exchange, 'default')
    assert result['observed'] == len(clients)
    assert CountedClient.comparisons <= 12 * len(clients)


@pytest_asyncio.fixture
async def activity_manager(pg_activity):
    await pg_activity.execute(MIGRATION.read_text())
    db = DatabaseManager(parsed.hostname, parsed.port, parsed.path[1:], parsed.username,
                         parsed.password or os.getenv('PGPASSWORD', ''), 1, 1)
    try:
        yield db
    finally:
        await db.disconnect()


@pytest.mark.asyncio
async def test_readonly_cursor_errors_and_cancel_release_single_lease(activity_manager):
    db = activity_manager
    with pytest.raises(SQLInjectionError):
        await db.consume_readonly('SELECT 1; SELECT 2', consume=dict)
    assert db.pool is None
    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        await db.consume_readonly('DELETE FROM trading.entry_risk_reservation RETURNING *', consume=dict)

    rows = []
    # 第二批查询失败，第一批应已逐条送达。
    with pytest.raises(asyncpg.DivisionByZeroError):
        await db.consume_readonly('SELECT 1/(i-129) FROM generate_series(1,300) i', consume=rows.append)
    assert len(rows) == 128
    assert db.pool.get_idle_size() == 1
    with pytest.raises(ZeroDivisionError):
        await db.consume_readonly('SELECT 1', consume=lambda row: 1 / 0)
    assert db.pool.get_idle_size() == 1

    def cancel_after_batch(row):
        if row['i'] == 128:
            asyncio.current_task().cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(db.consume_readonly(
            'SELECT i FROM generate_series(1,300) i', consume=cancel_after_batch))
    assert db.pool.get_idle_size() == 1
    assert await db.fetch_all('SELECT 1 AS value') == [{'value': 1}]


@pytest.mark.asyncio
async def test_collector_cursor_failure_before_boundary(activity_manager, pg_activity, monkeypatch):
    from ai_tuner.allocation import activity_evidence

    exchange = client()
    activity_manager.fetch_all = AsyncMock(wraps=activity_manager.fetch_all)
    monkeypatch.setattr(activity_evidence, '_COLLECTOR_INTENTS',
                        "SELECT $1::text AS account_id,'intent' AS kind,1/0 AS payload")
    with pytest.raises(asyncpg.DivisionByZeroError):
        await collect_entry_activity(activity_manager, exchange, 'default')
    activity_manager.fetch_all.assert_awaited_once_with(activity_evidence._COLLECTOR_RESERVATIONS, 'default')
    assert activity_manager.pool.get_idle_size() == 1
    assert not await pg_activity.fetchval(
        "SELECT EXISTS(SELECT FROM trading.entry_activity_source_fact WHERE kind='collection_boundary')")
    exchange.get_order_by_client_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_collector_streams_full_history_and_matches_legacy_adapter(activity_manager, pg_activity):
    from ai_tuner.allocation.activity_evidence import _COLLECTOR_RESERVATIONS

    db, conn = activity_manager, pg_activity
    # 两个客户均跨批，最后同毫秒的较大 id 分别为失败和终态。
    await conn.execute("""
        INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload)
        SELECT 'default','legacy_intent',$1::jsonb FROM generate_series(1,260)
    """, json.dumps(dict(reservation('cached'), created_at=stamp(1).isoformat())))
    for cid, order in [('old', 11), ('cached', 12)]:
        ob = terminal(observation(cid, order))
        await conn.execute("""
            INSERT INTO trading.entry_order_observation
              (account_id,client_order_id,symbol,order_id,side,status,orig_qty,executed_qty,outcome,
               raw_payload,payload_sha256,credential_fingerprint,source,batch_id,observed_at)
            SELECT 'default',$1,'AAAUSDT',$2,'BUY','CANCELED',3,2,'ok',$3::jsonb,$4,$5,$6,'test',$7
        """, cid, str(order), json.dumps(ob['raw_payload']), ob['payload_sha256'],
            ob['credential_fingerprint'], ob['source'], ob['observed_at'])
        if cid == 'old':
            await conn.execute("""
                INSERT INTO trading.entry_order_observation
                  (account_id,client_order_id,symbol,outcome,raw_payload,payload_sha256,
                   credential_fingerprint,source,batch_id,observed_at)
                SELECT 'default',cid,'AAAUSDT','order_not_found','{}',$1,$2,$3,'test',$4
                FROM generate_series(1,260), (VALUES ('old'),('cached')) v(cid)
            """, hashlib.sha256(b'{}').hexdigest(), ob['credential_fingerprint'], ob['source'], ob['observed_at'])

    legacy = PGWrapper(conn)
    legacy.execute = AsyncMock()
    expected = await collect_entry_activity(legacy, client(), 'default')
    db.fetch_all = AsyncMock(wraps=db.fetch_all)
    exchange = client()
    actual = await collect_entry_activity(db, exchange, 'default')
    db.fetch_all.assert_awaited_once_with(_COLLECTOR_RESERVATIONS, 'default')
    exchange.get_order_by_client_id.assert_awaited_once_with('AAAUSDT', 'old')
    assert actual['succeeded_client_order_ids'] == ['cached']
    assert actual['gaps'] == {'order_identity_conflict': 1}
    for key in ('started_ms', 'finished_ms', 'batch_id'):
        expected.pop(key)
        actual.pop(key)
    assert actual == expected
    assert db.pool.get_idle_size() == 1


@pytest.mark.asyncio
async def test_collector_first_identity_match_still_conflicts_and_negative_time_sorts_as_zero():
    db, exchange = DB([]), client()
    prior = [dict(observation('z', order), id=i, observed_at=stamp(-100))
             for i, order in enumerate((10, 11, 10), 1)]
    db.fetch_all = AsyncMock(side_effect=[[reservation('z'), reservation('a')], prior, []])
    exchange.get_order_by_client_id.side_effect = lambda symbol, cid: observation(cid)['raw_payload']
    result = await collect_entry_activity(db, exchange, 'default')
    assert [call.args[1] for call in exchange.get_order_by_client_id.await_args_list] == ['a', 'z']
    assert result['succeeded_client_order_ids'] == ['a']
    assert result['gaps'] == {'order_identity_conflict': 1}


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('limit', ['rows', 'bytes'])
async def test_reader_shared_budget_and_exact_limit(monkeypatch, stream, limit, caplog):
    from ai_tuner.allocation import activity_evidence as module

    tables = [[reservation()], [observation()], [], [fill()], [{'kind': 'note', 'payload': '敏感信息'}]]
    rows = [row for table in tables for row in table]
    size = sum(len(json.dumps(row, sort_keys=True, separators=(',', ':'), default=str).encode())
               for row in rows)
    monkeypatch.setattr(module, '_MAX_ACTIVITY_ROWS', len(rows))
    monkeypatch.setattr(module, '_MAX_ACTIVITY_BYTES', size)

    class Stream:
        async def consume_readonly(self, query, *args, consume):
            for row in self.tables.pop(0):
                consume(row)

    def adapter():
        db = Stream() if stream else DB([])
        db.tables = tables.copy()
        db.fetch_all = AsyncMock(side_effect=([] if stream else tables) + [[{'healthy': True}]])
        return db

    result = await read_activity_evidence(adapter(), 'default', 100, 300, ['hrs'])
    assert result['hrs'] == project(tables[0], tables[1], tables[3], tables[4])
    assert result['hrs']['owned_entry_fills'] == 1

    if limit == 'rows':
        monkeypatch.setattr(module, '_MAX_ACTIVITY_ROWS', len(rows) - 1)
    else:
        monkeypatch.setattr(module, '_MAX_ACTIVITY_BYTES', size - 1)
    monkeypatch.setattr(module, 'project_activity_evidence', lambda *a, **kw: pytest.fail('partial projection'))
    db = adapter()
    result = await read_activity_evidence(db, 'default', 100, 300, iter(['hrs', 'new_coin']))
    assert db.fetch_all.await_count == (0 if stream else 5)
    assert set(result) == {'hrs', 'new_coin'}
    reason = f'activity_{limit}_budget_exceeded'
    for report in result.values():
        assert report == dict(account_id='default', start_ms=100, end_ms=300,
                              owned_entry_fills=None, verified_filled_entry_orders=None,
                              coverage_complete=False, source_id='entry-activity:unavailable',
                              reasons=['activity_source_unavailable', reason])
    assert reason in caplog.text and '敏感信息' not in caplog.text


@pytest.mark.asyncio
async def test_reader_runtime_tables_share_budget(monkeypatch):
    from ai_tuner.allocation import activity_evidence as module

    class Stream:
        fetch_all = AsyncMock()

        async def consume_readonly(self, query, *args, consume):
            if query == module._WINDOW_FACTS:
                assert args == ('default', 100, 300)
                consume(dict(kind='protocol_window', payload=dict(version=module.CERT_VERSION)))
            elif 'FROM trading.entry_protocol_' in query:
                consume({'account_id': 'default'})

    monkeypatch.setattr(module, '_MAX_ACTIVITY_ROWS', 4)
    result = await read_activity_evidence(Stream(), 'default', 100, 300, ['hrs'])
    assert 'activity_rows_budget_exceeded' in result['hrs']['reasons']
    Stream.fetch_all.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_reader_repeated_cancellation_waits_for_projection(monkeypatch, failure):
    import threading
    from ai_tuner.allocation import activity_evidence as module

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def project_in_thread(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(5)
            if failure:
                raise ValueError('worker failure after cancellation')
            return {}
        finally:
            finished.set()

    monkeypatch.setattr(module, 'project_activity_evidence', project_in_thread)
    db = DB([])
    db.fetch_all = AsyncMock(side_effect=[[], [], [], [], [], [{'healthy': True}]])
    reader = asyncio.create_task(read_activity_evidence(db, 'default', 100, 300, ['hrs']))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(2):
            reader.cancel()
            await asyncio.sleep(0)
            assert not reader.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert finished.is_set()


@pytest.mark.asyncio
async def test_reader_streams_multiple_batches_and_releases_lease(activity_manager, pg_activity, monkeypatch):
    from ai_tuner.allocation import activity_evidence as module

    await pg_activity.execute("""
        ALTER TABLE trading.execution_fact_cursor ADD COLUMN raw text;
        INSERT INTO trading.execution_fact_cursor
        SELECT 'default','userTrades','AAAUSDT',i,i+1,true,'ok',repeat('x',1200)
        FROM generate_series(1,260) i;
        INSERT INTO trading.execution_fact_fill
        SELECT 'default','AAAUSDT',i,10,'BUY',2,now() FROM generate_series(1,260) i
    """)
    db = activity_manager
    db.fetch_all = AsyncMock(wraps=db.fetch_all)
    expected = await read_activity_evidence(PGWrapper(pg_activity), 'default', 100, 300, ['hrs'])
    assert expected['hrs']['source_id'].startswith('entry-activity:sha256:')
    assert await read_activity_evidence(db, 'default', 100, 300, ['hrs']) == expected
    assert db.fetch_all.await_count == 1
    assert db.pool.get_idle_size() == 1
    monkeypatch.setattr(module, '_MAX_ACTIVITY_ROWS', 150)
    result = await read_activity_evidence(db, 'default', 100, 300, ['hrs'])
    assert 'activity_rows_budget_exceeded' in result['hrs']['reasons']
    monkeypatch.setattr(module, '_OBSERVATIONS', 'SELECT $1::text,1/(i-129) FROM generate_series(1,300) i')
    result = await read_activity_evidence(db, 'default', 100, 300, ['hrs'])
    assert result['hrs']['reasons'] == ['activity_source_unavailable']
    assert db.fetch_all.await_count == 1
    assert db.pool.get_idle_size() == 1
    assert await db.fetch_all('SELECT 1 AS value') == [{'value': 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['empty', 'one', 'pm', 'archive', 'gap'])
async def test_reader_cursor_digest_and_symbol_coverage_match_original_rows(monkeypatch, case):
    from decimal import Decimal
    from ai_tuner.allocation import activity_evidence as module

    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'default')
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', '200')
    monkeypatch.setattr(module, '_CURSOR_BLOCK_BYTES', 67)
    left = dict(cursor(), covered_until_ms=199, raw='大' * 240, timestamp=stamp(199), cost=Decimal('1.20'))
    if case == 'archive':
        left['source'] = 'fapi/pm-archive-userTrades'
    right = dict(cursor(), source='fapi/userTrades', window_start_ms=201 if case == 'gap' else 200)
    rows = [left, dict(cursor(), symbol='BBBUSDT'), dict(right, request_status='failed'),
            dict(right, page_complete=False), dict(right, income_type='OTHER'),
            dict(right, account_id='other'), left, right]
    if case in ('empty', 'one'):
        rows = rows[:int(case == 'one')]
    facts = protocol_facts() + [batch([])]
    expected = project(facts=facts, cursors=rows)
    assert expected['coverage_complete'] is (case in ('pm', 'archive'))

    original = module.coverage_watermark
    checked = []

    def coverage(selected, *args):
        selected = list(selected)
        checked.append(len(selected))
        assert all(row.get('symbol') == 'AAAUSDT' for row in selected)
        return original(selected, *args)

    monkeypatch.setattr(module, 'coverage_watermark', coverage)
    db = DB([])
    db.fetch_all = AsyncMock(side_effect=[[], [], rows, [], facts, [{'healthy': True}]])
    actual = await read_activity_evidence(db, 'default', 100, 300, ['hrs'])
    assert actual['hrs'] == expected
    assert checked == [sum(row['symbol'] == 'AAAUSDT' for row in rows)]


@pytest.mark.asyncio
async def test_reader_cursor_budget_charges_uncompressed_full_rows(monkeypatch):
    from ai_tuner.allocation import activity_evidence as module

    monkeypatch.setattr(module, '_MAX_ACTIVITY_BYTES', 2048)
    db = DB([])
    db.fetch_all = AsyncMock(side_effect=[[], [], [dict(cursor(), raw='x' * 5000)]])
    result = await read_activity_evidence(db, 'default', 100, 300, ['hrs'])
    assert 'activity_bytes_budget_exceeded' in result['hrs']['reasons']
    assert db.fetch_all.await_count == 3


@pytest.mark.asyncio
async def test_activity_read_contention_never_starts_a_second_history(monkeypatch):
    from ai_tuner.allocation import activity_evidence as module
    first, other = DB([]), DB([])
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        await release.wait()
        return []

    first.fetch_all, other.fetch_all = AsyncMock(side_effect=hold), AsyncMock(return_value=[])
    reader = asyncio.create_task(read_activity_evidence(first, 'default', 1, 5, ['hrs']))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        monkeypatch.setattr(module, '_READER_WAIT_SECONDS', 0)
        report = await read_activity_evidence(other, 'default', 1, 5, ['hrs'])
        assert report['hrs']['reasons'] == ['activity_source_unavailable', 'activity_reader_busy']
        assert report['hrs']['owned_entry_fills'] is None and not report['hrs']['coverage_complete']
        other.fetch_all.assert_not_awaited()
        monkeypatch.setattr(module, '_READER_WAIT_SECONDS', 5)
        waiter = asyncio.create_task(read_activity_evidence(other, 'default', 1, 5, ['hrs']))
        await asyncio.sleep(0)
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        other.fetch_all.assert_not_awaited()
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    await read_activity_evidence(other, 'default', 1, 5, ['hrs'])
    assert other.fetch_all.await_count == 6


@pytest.mark.asyncio
async def test_history_process_uses_fresh_readonly_connection_and_matches_activity(activity_manager, pg_activity):
    from ai_tuner.monitor.history_process import run_worker
    await pg_activity.execute("""
        INSERT INTO trading.execution_fact_cursor
        SELECT 'default','userTrades','AAAUSDT',i,i+1,true,'ok' FROM generate_series(1,300) i
    """)
    expected = await read_activity_evidence(activity_manager, 'default', 100, 300, ['hrs'])
    capital, activity = await run_worker(
        activity_manager, dict(account_id='default', start_ms=100, end_ms=300, strategies=['hrs']),
        dict(timeout_seconds=30, reserve_mib=32, max_worker_mib=512, poll_ms=100))
    assert activity['hrs'] == {k: expected['hrs'][k] for k in activity['hrs']}
    assert activity['hrs']['source_id'].startswith('entry-activity:sha256:')
    assert capital['hrs']['coverage_complete'] is False
    assert not await pg_activity.fetchval(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name='ai_shadow_reader' AND datname=current_database()")


@pytest.mark.asyncio
async def test_reader_preserves_snapshot_across_independent_commit(activity_manager, pg_activity):
    from ai_tuner.monitor.history_process import read_once
    db = activity_manager
    await pg_activity.execute("CREATE TABLE trading.snapshot_probe(v int); INSERT INTO trading.snapshot_probe VALUES(1)")
    observations = []
    async def probe(reader, *args):
        rows = await reader.fetch_all("SELECT v, current_setting('transaction_read_only') AS ro FROM trading.snapshot_probe")
        observations.append(rows)
        if len(observations) == 1:
            await pg_activity.execute("UPDATE trading.snapshot_probe SET v=2")
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                await reader.fetch_all("DELETE FROM trading.snapshot_probe")
        return {}
    await read_once(dict(host=db.host,port=db.port,user=db.user,password=db._password,database=db.database),
                    dict(account_id='default',start_ms=1,end_ms=2,strategies=['hrs']), probe, probe)
    assert observations == [[dict(v=1, ro='on')]] * 2
    assert await pg_activity.fetchval("SELECT v FROM trading.snapshot_probe") == 2


def test_activity_strings_are_bounded_and_type_preserving():
    from ai_tuner.allocation import activity_evidence as module
    class Label(str):
        pass
    pool = {}
    a = ''.join(['abc','123'])
    b = ''.join(['abc','123'])
    assert module._share_text(pool, a) is module._share_text(pool, b)
    for value in (Label(a), 1, True, None, a*100, {}, []):
        assert module._share_text(pool, value) is value
    for i in range(5000):
        assert module._share_text(pool, str(i)) == str(i)
    assert len(pool) <= 2048


@pytest.mark.asyncio
async def test_four_activity_low_memory_cannot_prove_inactivity(monkeypatch):
    from ai_tuner.monitor import history_process
    monkeypatch.setenv('TRADING_PORTFOLIO', 'four-v1')
    monkeypatch.setattr(history_process, '_pressure', lambda pid, cfg: True)

    class Reader:
        async def consume_readonly(self, query, *args, consume):
            consume({'account_id':'default'})

    result = await read_activity_evidence(Reader(), 'default', 100, 300, ['btc_eth_aggressive'])
    r = result['btc_eth_aggressive']
    assert 'activity_memory_pressure' in r['reasons']
    assert r['coverage_complete'] is False and r['owned_entry_fills'] is None


@pytest.mark.asyncio
async def test_daily_projection_keeps_cutover_and_failed_pages(pg_activity, monkeypatch):
    from ai_tuner.allocation import activity_evidence as a
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', '200')
    await pg_activity.execute("""
        ALTER TABLE trading.execution_fact_cursor ADD COLUMN income_type text, ADD COLUMN id serial;
        INSERT INTO trading.execution_fact_cursor VALUES
          ('default','fapi/pm-archive-userTrades','AAAUSDT',100,199,true,'ok'),
          ('default','fapi/userTrades','AAAUSDT',200,300,true,'ok'),
          ('default','userTrades','AAAUSDT',100,120,false,'error'),
          ('default','fapi/income','AAAUSDT',100,300,true,'ok');
    """)
    for expected in (True, False):
        all_rows = await pg_activity.fetch("SELECT * FROM trading.execution_fact_cursor")
        rows = await pg_activity.fetch(a._DAILY_FILL_CURSORS, 'default', list(a.FILL_SOURCES))
        assert len(rows) == 3 and set(rows[0].keys()) == set(a._CoverageRow.__slots__)
        assert a._covered(rows,'default','AAAUSDT',100,300) == a._covered(
            all_rows,'default','AAAUSDT',100,300) == expected
        await pg_activity.execute("UPDATE trading.execution_fact_cursor SET page_complete=false WHERE source='fapi/userTrades'")


@pytest.mark.asyncio
async def test_projection_pressure_after_database_read_preserves_unavailable(monkeypatch):
    from ai_tuner.monitor import history_process
    import threading
    monkeypatch.setenv('TRADING_PORTFOLIO', 'four-v1')
    caller = threading.get_ident()
    monkeypatch.setattr(history_process, '_pressure',
                        lambda pid, cfg: threading.get_ident() != caller)

    class Reader:
        async def consume_readonly(self, query, *args, consume):
            pass

        async def fetch_all(self, *args):
            return [{'healthy': True}]

    result = await read_activity_evidence(Reader(), 'default', 100, 300,
                                          ['btc_eth_aggressive'], daily_fill_projection=True)
    row = result['btc_eth_aggressive']
    assert 'activity_memory_pressure' in row['reasons']
    assert row['source_id'] == 'entry-activity:unavailable'
    assert not row['coverage_complete'] and row['owned_entry_fills'] is None
