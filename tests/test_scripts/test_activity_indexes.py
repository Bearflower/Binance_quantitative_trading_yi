"""Local PG only. Measure the existing queries, including the full evidence window."""
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from ai_tuner.allocation import activity_evidence as activity
from scripts.hrs_entry_protocol_publish import _snapshot_copy_sql


@pytest.mark.asyncio
async def test_activity_indexes(tmp_path):
    import asyncpg
    dsn = os.getenv('ENTRY_ACTIVITY_TEST_DSN')
    if not dsn:
        pytest.skip('requires disposable entry_activity_tests')
    target = urlsplit(dsn)
    assert target.hostname == '127.0.0.1' and target.path == '/entry_activity_tests'
    assert not (target.query or target.fragment or target.password)
    schema = 'measure_' + uuid4().hex
    root = Path(__file__).resolve().parents[2] / 'database/postgres'
    sql = (root / 'ops/2026-12-13-activity-indexes.sql').read_text()
    def scoped(query):
        return query.replace('trading.', schema + '.')
    def run():
        return subprocess.run(['psql', '-X', '-d', dsn], input=scoped(sql), text=True,
                              capture_output=True, timeout=60)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f'CREATE SCHEMA {schema}')
        ddl = (root / 'migrations/2026-11-17-entry-activity.sql').read_text()
        await conn.execute(scoped(ddl[ddl.index('CREATE TABLE'):ddl.index('CREATE TABLE IF NOT EXISTS trading.entry_order')]))
        await conn.execute(scoped("""
        CREATE TABLE trading.execution_fact_fill(account_id text,symbol text,trade_time_utc timestamptz);
        INSERT INTO trading.execution_fact_fill VALUES ('main','X1',now());
        INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload,observed_at)
        SELECT CASE WHEN n%7=0 THEN 'other' ELSE 'main' END,
          CASE WHEN n%997=0 THEN 'intent' WHEN n%421=0 THEN 'protocol_window'
               WHEN n%5=0 THEN 'collection_boundary' WHEN n%31=0 THEN 'collection_batch'
               ELSE 'flat_position' END,
          jsonb_build_object('symbol','X'||(n%30),'at_ms',n,'data',repeat('x',150)),
          now()-((100000-n)*60 + CASE WHEN n%503=0 THEN 86400 ELSE 0 END)*interval '1 second'
        FROM generate_series(1,100000) n;
        ANALYZE trading.entry_activity_source_fact;
        """))
        # Freeze the one-hour boundary on both runs, without keeping a transaction
        # open across concurrent builds.
        hour = await conn.fetchval('SELECT now()')
        branch = _snapshot_copy_sql('main').split('UNION ALL')[1].strip()
        queries = {
            'intents': (activity._COLLECTOR_INTENTS, 'main'),
            'hrs': (branch,),
            'recent': (activity._RECENT_FLAT.replace('now()', '$2::timestamptz'), 'main', hour),
            'window': (activity._WINDOW_FACTS, 'main', 0, 2000000000000),
        }
        def rechecks(plan):
            return plan.get('Rows Removed by Index Recheck', 0) + sum(
                rechecks(child) for child in plan.get('Plans', ()))

        async def measure():
            rows = {}
            for name, (query, *args) in queries.items():
                query = scoped(query)
                result = await conn.fetch(query, *args)
                rows[name] = sorted(map(tuple, result)) if name == 'recent' else result
                info = await conn.fetchval('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) ' + query, *args)
                plan = json.loads(info)[0]['Plan']
                print(name, len(result), plan['Shared Hit Blocks'], plan['Shared Read Blocks'],
                      rechecks(plan), 'brin' in info, 'protocol_idx' in info)
            return rows
        before = await measure()
        await conn.execute(scoped('CREATE TABLE trading.activity_flat_brin (n int)'))
        assert run().returncode != 0
        assert await conn.fetchval(scoped("SELECT to_regclass('trading.activity_protocol_idx') IS NULL"))
        await conn.execute(scoped('DROP TABLE trading.activity_flat_brin'))
        first = run()
        assert first.returncode == 0, first.stderr
        assert before == await measure()
        print(await conn.fetch('SELECT indexname,pg_relation_size(indexrelid) AS bytes '
                               'FROM (SELECT indexrelname AS indexname,indexrelid FROM pg_stat_user_indexes '
                               'WHERE schemaname=$1) i', schema))
        assert run().returncode != 0
    finally:
        await conn.execute(f'DROP SCHEMA {schema} CASCADE')
        await conn.close()
