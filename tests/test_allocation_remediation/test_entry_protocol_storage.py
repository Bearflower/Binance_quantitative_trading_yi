"""Role separation and append-only admission before an HRS producer can enter."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT/'database/postgres/migrations/2026-12-04-hrs-entry-protocol.sql'
DSN = os.getenv('ENTRY_PROTOCOL_TEST_DSN','')
if DSN:
    endpoint=urlsplit(DSN)
    if endpoint.hostname not in ('localhost','127.0.0.1','::1') or endpoint.path!='/entry_protocol_tests':
        raise ValueError('only isolated local entry_protocol_tests is allowed')


@pytest_asyncio.fixture
async def protocol_db():
    if not DSN:
        pytest.skip('set isolated local ENTRY_PROTOCOL_TEST_DSN')
    conn=await asyncpg.connect(DSN)
    await conn.execute("""DROP SCHEMA IF EXISTS trading CASCADE; CREATE SCHEMA trading;
    CREATE TABLE trading.entry_risk_reservation(client_order_id text PRIMARY KEY,account_id text,
      strategy_id text,symbol text,quantity numeric,geometry jsonb,state text,created_at timestamptz DEFAULT now());
    DO $$ BEGIN
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='trading_user') THEN CREATE ROLE trading_user NOLOGIN; END IF;
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='trading_migration_admin') THEN CREATE ROLE trading_migration_admin NOLOGIN; END IF;
    END $$;
    GRANT USAGE ON SCHEMA trading TO trading_user,trading_migration_admin;
    GRANT SELECT,INSERT,UPDATE,DELETE ON trading.entry_risk_reservation TO trading_user;""")
    await conn.execute((ROOT/'database/postgres/migrations/2026-11-17-entry-activity.sql').read_text())
    await conn.execute(MIGRATION.read_text())
    boundary=await conn.fetchval("""INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload)
     VALUES('default','capture_boundary',$1::jsonb) RETURNING id""",json.dumps(dict(
        source_version='hrs_entry_transport_v2',profile_hash='a'*64,credential_fingerprint='b'*64)))
    try:
        yield conn,boundary
    finally:
        if conn.is_in_transaction():await conn.execute('ROLLBACK')
        await conn.execute('RESET ROLE')
        await conn.close()


async def admit(conn,boundary,generation=1):
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        return await conn.fetchval("""INSERT INTO trading.entry_protocol_runtime_admission
        (account_id,slot_id,generation,container_id,profile_boundary_id,profile_hash,credential_fingerprint,producer_started_at,runtime_metadata)
        VALUES('default','11111111-1111-4111-8111-111111111111',$2,$3,$1,$4,$5,clock_timestamp()-CASE WHEN $2::bigint=1 THEN interval '10 seconds' ELSE interval '1 second' END,'{}') RETURNING id""",
        boundary,generation,'c'*64,'a'*64,'b'*64)


@pytest.mark.asyncio
async def test_reviewer_can_certify_but_cannot_forge_intent_or_boundary(protocol_db):
    conn,boundary=protocol_db
    await admit(conn,boundary)
    for kind in ('intent','intent_state','capture_boundary','legacy_intent'):
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
            with pytest.raises(asyncpg.RaiseError,match='reviewer'):
                await conn.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES('default',$1,'{}')",kind)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        await conn.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES('default','protocol_window','{\"version\":\"hrs_entry_protocol_v2\"}')")


@pytest.mark.asyncio
async def test_reviewer_cannot_downgrade_certificate_or_backdate_predecessor_stop(protocol_db):
    conn,boundary=protocol_db
    await admit(conn,boundary)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        with pytest.raises(asyncpg.RaiseError,match='v2 certificate'):
            await conn.execute("INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES('default','protocol_window','{}')")
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        with pytest.raises(asyncpg.RaiseError,match='stopped runtime'):
            await conn.execute("""INSERT INTO trading.entry_protocol_runtime_event
             (account_id,slot_id,generation,kind,event_time,event_key,payload)
             VALUES('default','11111111-1111-4111-8111-111111111111',1,'stopped',clock_timestamp()-interval '1 day',$1,$2::jsonb)""",
             'd'*64,json.dumps({'container_id':'c'*64,'restart_disabled':True}))


@pytest.mark.asyncio
async def test_business_cannot_admit_but_boot_claim_is_exclusive_and_immutable(protocol_db):
    conn,boundary=protocol_db
    await admit(conn,boundary)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        await conn.execute("""INSERT INTO trading.entry_protocol_boot_claim
          (account_id,slot_id,generation,boot_id,credential_fingerprint)
          VALUES('default','11111111-1111-4111-8111-111111111111',1,'22222222-2222-4222-8222-222222222222',$1)""",'b'*64)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute("""INSERT INTO trading.entry_protocol_boot_claim
            (account_id,slot_id,generation,boot_id,credential_fingerprint)
            VALUES('default','11111111-1111-4111-8111-111111111111',1,'33333333-3333-4333-8333-333333333333',$1)""",'b'*64)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("DELETE FROM trading.entry_protocol_boot_claim")
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("INSERT INTO trading.entry_protocol_runtime_admission(account_id) VALUES('default')")
    with pytest.raises(asyncpg.RaiseError,match='append-only'):
        await conn.execute("DELETE FROM trading.entry_protocol_runtime_admission")


@pytest.mark.asyncio
async def test_rearm_requires_stopped_predecessor_and_old_generation_cannot_claim(protocol_db):
    conn,boundary=protocol_db
    await admit(conn,boundary)
    with pytest.raises(asyncpg.RaiseError,match='stopped predecessor'):
        await admit(conn,boundary,2)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        await conn.execute("""INSERT INTO trading.entry_protocol_runtime_event
         (account_id,slot_id,generation,kind,event_time,event_key,payload)
         VALUES('default','11111111-1111-4111-8111-111111111111',1,'stopped',clock_timestamp()-interval '2 seconds',$1,$2::jsonb)""",
         'd'*64,json.dumps(dict(container_id='c'*64,restart_disabled=True)))
    await admit(conn,boundary,2)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.RaiseError,match='current admission'):
            await conn.execute("""INSERT INTO trading.entry_protocol_boot_claim
             (account_id,slot_id,generation,boot_id,credential_fingerprint)
             VALUES('default','11111111-1111-4111-8111-111111111111',1,'44444444-4444-4444-8444-444444444444',$1)""",'b'*64)


@pytest.mark.asyncio
async def test_migration_is_idempotent_and_review_role_has_no_ddl(protocol_db):
    conn,_=protocol_db
    await conn.execute(MIGRATION.read_text())
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute('CREATE TABLE trading.protocol_should_not_exist(x integer)')
    assert not await conn.fetchval("SELECT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls FROM pg_roles WHERE rolname='entry_protocol_reviewer'")


@pytest.mark.asyncio
async def test_transport_receipt_links_submitting_capture_and_boot_once(protocol_db):
    conn,boundary=protocol_db
    await admit(conn,boundary)
    await conn.execute('ALTER TABLE trading.entry_risk_reservation ADD COLUMN price numeric, ADD COLUMN revision bigint')
    geometry=json.dumps(dict(entry_side='SELL',entry_protocol_slot='11111111-1111-4111-8111-111111111111',entry_protocol_version='hrs_entry_transport_v2'))
    await conn.execute("""INSERT INTO trading.entry_risk_reservation
     (client_order_id,account_id,strategy_id,symbol,quantity,price,revision,state,geometry)
     VALUES('risk_protocol','default','hrs','ETHUSDT',1,100,8,'reserved',$1::jsonb)""",geometry)
    await conn.execute("UPDATE trading.entry_risk_reservation SET state='submitting' WHERE client_order_id='risk_protocol'")
    fact=await conn.fetchval("SELECT max(id) FROM trading.entry_activity_source_fact WHERE kind='intent_state'")
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        await conn.execute("""INSERT INTO trading.entry_protocol_boot_claim
         (account_id,slot_id,generation,boot_id,credential_fingerprint)
         VALUES('default','11111111-1111-4111-8111-111111111111',1,'22222222-2222-4222-8222-222222222222',$1)""",'b'*64)
    sql="""INSERT INTO trading.entry_protocol_transport_receipt
       (receipt_id,account_id,client_order_id,intent_fact_id,slot_id,generation,boot_id,profile_hash,symbol,side,quantity,order_type,limit_price)
       VALUES($1,'default','risk_protocol',$2,'11111111-1111-4111-8111-111111111111',1,'22222222-2222-4222-8222-222222222222',$3,'ETHUSDT',$4,1,'LIMIT',100)"""
    import uuid
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.RaiseError,match='captured'):
            await conn.execute(sql,uuid.uuid4(),fact,'a'*64,'BUY')
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        await conn.execute(sql,uuid.uuid4(),fact,'a'*64,'SELL')
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE trading_user')
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(sql,uuid.uuid4(),fact,'a'*64,'SELL')
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(sql,uuid.uuid4(),fact,'a'*64,'SELL')
