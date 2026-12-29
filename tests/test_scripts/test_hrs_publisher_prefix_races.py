"""Real local PostgreSQL races for the publisher's immutable readset watermark.

These are managed-writer fence tests, not protocol-role/schema deployment tests.
The latter remain covered by test_entry_protocol_storage.py.
"""
import asyncio
import json
import os
from urllib.parse import urlsplit

import asyncpg
import pytest
import pytest_asyncio

from scripts.hrs_entry_protocol_publish import _counts_sql, _observation_counts

DSN=os.getenv('HRS_PUBLISHER_TEST_DSN','')
if DSN:
    endpoint=urlsplit(DSN)
    if endpoint.hostname not in ('localhost','127.0.0.1','::1') or endpoint.path!='/hrs_publisher_race_tests':
        raise ValueError('only isolated local hrs_publisher_race_tests is allowed')
TABLES={
    'facts':'entry_activity_source_fact',
    'admissions':'entry_protocol_runtime_admission',
    'boots':'entry_protocol_boot_claim',
    'events':'entry_protocol_runtime_event',
    'transports':'entry_protocol_transport_receipt',
}

@pytest_asyncio.fixture
async def connections():
    if not DSN:pytest.skip('set isolated local HRS_PUBLISHER_TEST_DSN')
    reader=await asyncpg.connect(DSN);writer=await asyncpg.connect(DSN);observer=await asyncpg.connect(DSN)
    await reader.execute("""DROP SCHEMA IF EXISTS trading CASCADE; CREATE SCHEMA trading;
    CREATE FUNCTION trading.immutable_input() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable input'; END $$;""")
    for table in TABLES.values():
        await reader.execute(f"""CREATE TABLE trading.{table} (
            id bigserial PRIMARY KEY,account_id text NOT NULL,kind text,
            payload jsonb NOT NULL DEFAULT '{{}}',event_time timestamptz NOT NULL DEFAULT clock_timestamp(),
            observed_at timestamptz NOT NULL DEFAULT clock_timestamp());
        CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON trading.{table}
            FOR EACH ROW EXECUTE FUNCTION trading.immutable_input();
        CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON trading.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION trading.immutable_input();
        ALTER TABLE trading.{table} ENABLE ALWAYS TRIGGER immutable_row;
        ALTER TABLE trading.{table} ENABLE ALWAYS TRIGGER immutable_truncate;""")
    try:yield reader,writer,observer
    finally:
        await asyncio.gather(reader.close(),writer.close(),observer.close())

async def counts(conn):
    return json.loads(await conn.fetchval(_counts_sql('default')))

async def fence(conn):
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('default',7183))")


async def observation_counts(conn):
    class SQL:
        def query_json(self, sql):
            return sql
    return json.loads(await conn.fetchval(_observation_counts(SQL(), 'default')))


@pytest.mark.asyncio
@pytest.mark.parametrize('key', ['facts', 'admissions', 'events'])
async def test_observation_read_before_fence_detects_low_id_late_append(connections, key):
    reader, writer, _ = connections
    table = TABLES[key]
    await reader.execute(f"INSERT INTO trading.{table}(id,account_id,kind) VALUES(1000,'default','capture_boundary')")
    # The expensive observation SELECT can finish without the account fence.
    original = await observation_counts(reader)
    async with writer.transaction():
        await fence(writer)
        await writer.execute(f"INSERT INTO trading.{table}(id,account_id,kind) VALUES(1,'default',$1)",
                             'capture_boundary' if key == 'facts' else 'continuity_gap')
    async with reader.transaction():
        await fence(reader)
        current = await observation_counts(reader)
        assert current[key] == original[key] + 1
        assert await reader.fetchval(f'SELECT max(id) FROM trading.{table}') == 1000
        # A mismatching prefix must be retried before inspecting Docker.
        assert current != original


@pytest.mark.asyncio
async def test_observation_prefix_ignores_unrelated_facts_and_other_accounts(connections):
    reader, writer, _ = connections
    original = await observation_counts(reader)
    async with writer.transaction():
        await fence(writer)
        for key, table in TABLES.items():
            await writer.execute(f"INSERT INTO trading.{table}(account_id,kind) VALUES('other','capture_boundary')")
            if key not in ('admissions', 'events'):
                await writer.execute(f"INSERT INTO trading.{table}(account_id,kind) VALUES('default','intent')")
    async with reader.transaction():
        await fence(reader)
        assert await observation_counts(reader) == original

@pytest.mark.asyncio
@pytest.mark.parametrize('key',list(TABLES))
async def test_any_append_between_snapshot_and_final_fence_changes_the_exact_count(connections,key):
    reader,writer,_=connections
    async with reader.transaction():
        await fence(reader);original=await counts(reader)
    # Off-fence computation: a managed writer can now commit any input family.
    async with writer.transaction():
        await fence(writer)
        await writer.execute(f"INSERT INTO trading.{TABLES[key]}(account_id,kind,payload,event_time) VALUES('default',$1,$2::jsonb,clock_timestamp()-interval '1 day')",
            'protocol_window' if key=='facts' else 'continuity_gap',
            json.dumps({'runtime_metadata':{'running':True},'late_contrary':True}))
    async with reader.transaction():
        await fence(reader);current=await counts(reader)
        assert current!=original and current[key]==original[key]+1
        # This is the publisher's WAITING path: no candidate certificate INSERT.
    if key!='facts':assert await reader.fetchval('SELECT count(*) FROM trading.entry_activity_source_fact')==0

@pytest.mark.asyncio
async def test_commit_of_lower_identity_is_detected_even_when_max_identity_is_unchanged(connections):
    reader,writer,_=connections
    await reader.execute("INSERT INTO trading.entry_activity_source_fact(id,account_id,kind) VALUES(1000,'default','capture_boundary')")
    lower=await writer.fetchval("SELECT nextval('trading.entry_activity_source_fact_id_seq')")
    async with reader.transaction():
        await fence(reader);original=await counts(reader)
    async with writer.transaction():
        await fence(writer)
        await writer.execute("INSERT INTO trading.entry_activity_source_fact(id,account_id,kind) VALUES($1,'default','intent_state')",lower)
    async with reader.transaction():
        await fence(reader)
        assert await reader.fetchval('SELECT max(id) FROM trading.entry_activity_source_fact')==1000
        assert (await counts(reader))['facts']==original['facts']+1

@pytest.mark.asyncio
async def test_managed_late_live_writer_after_final_count_cannot_commit_until_certificate_fence_releases(connections):
    reader,writer,observer=connections
    tx=reader.transaction();await tx.start();await fence(reader)
    expected=await counts(reader)
    writer_pid=await writer.fetchval('SELECT pg_backend_pid()')
    async def late_writer():
        async with writer.transaction():
            await fence(writer)
            await writer.execute("""INSERT INTO trading.entry_protocol_runtime_event(account_id,kind,payload,event_time)
                VALUES('default','continuity_gap','{"runtime_metadata":{"running":true}}',clock_timestamp()-interval '1 day')""")
    task=asyncio.create_task(late_writer())
    try:
        for _ in range(100):
            blocked=await observer.fetchval('SELECT cardinality(pg_blocking_pids($1))>0',writer_pid)
            if blocked:break
            await asyncio.sleep(.01)
        assert blocked and not task.done()
        assert await counts(reader)==expected
        await reader.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES('default','protocol_window',$1::jsonb)",json.dumps({"candidate":True}))
        await tx.commit()
        await asyncio.wait_for(task,2)
        assert (await counts(reader))['events']==expected['events']+1
    finally:
        if reader.is_in_transaction():await tx.rollback()
        if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)

@pytest.mark.asyncio
@pytest.mark.parametrize('operation',['UPDATE','DELETE','TRUNCATE'])
async def test_readset_immutability_prevents_count_neutral_replacement(connections,operation):
    reader,_,_=connections
    await reader.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind) VALUES('default','intent')")
    sql={
        'UPDATE':"UPDATE trading.entry_activity_source_fact SET payload=jsonb_build_object('tampered',true)",
        'DELETE':'DELETE FROM trading.entry_activity_source_fact',
        'TRUNCATE':'TRUNCATE trading.entry_activity_source_fact',
    }[operation]
    with pytest.raises(asyncpg.RaiseError,match='immutable input'):await reader.execute(sql)
    assert (await counts(reader))['facts']==1


@pytest.mark.asyncio
async def test_observation_copy_keeps_all_negative_evidence_and_raw_count(connections):
    from scripts import hrs_entry_protocol_publish as pub
    reader, writer, _ = connections
    await reader.execute("""ALTER TABLE trading.entry_protocol_runtime_event ADD COLUMN slot_id text DEFAULT 'a',
             ADD COLUMN generation bigint DEFAULT 1;
        INSERT INTO trading.entry_protocol_runtime_event(account_id,kind,event_time)
        SELECT 'default','observed',to_timestamp(10000-i) FROM generate_series(1,1000) i;
        INSERT INTO trading.entry_protocol_runtime_event(account_id,kind,generation,event_time)
        VALUES ('default','observed',2,to_timestamp(10)),('default','observed',2,to_timestamp(10)),
               ('default','stopped',1,to_timestamp(100)),('default','missing',1,to_timestamp(20)),
               ('default','continuity_gap',2,to_timestamp(5)),('default','source_denied',2,to_timestamp(1)),
               ('other','observed',2,to_timestamp(20));""")
    sql = pub._observation_snapshot_copy_sql('default')
    data = await reader.fetch(sql[len('COPY ('):-len(') TO STDOUT')])
    class Session:
        def copy_json_stream(self, query):
            assert query == sql
            for marker, body in data:
                yield marker, json.loads(body)
    snap = pub._observation_snapshot(Session(), 'default')
    assert sorted(e['id'] for e in snap['runtime']['events']) == [1,1002,1003,1004,1005,1006]
    expected = pub._observation_snapshot_counts(snap,'default')
    assert expected['events'] == 1006 and expected == await observation_counts(reader)
    await writer.execute("INSERT INTO trading.entry_protocol_runtime_event(id,account_id,kind) VALUES(-1,'default','observed')")
    assert expected != await observation_counts(reader)
