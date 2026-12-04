"""A boot claim commits before entry; a later process cannot inherit permission."""
import asyncio
import uuid
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio

from shared.binance_api import LocalOrderValidationError
from tests.test_allocation_remediation.test_entry_protocol_storage import protocol_db,admit,DSN


@pytest.mark.parametrize('unified,mode,valid',[
    (False,'classic_um',True),(True,'portfolio_margin',True),
    (False,'portfolio_margin',False),(True,'classic_um',False),(False,None,False)])
def test_profile_binds_actual_client_account_mode(monkeypatch,unified,mode,valid):
    from strategies.hrs import entry_protocol_runtime as mod
    slot='11111111-1111-4111-8111-111111111111'
    client=SimpleNamespace(entry_capture_account_id='default',entry_capture_slot=slot,use_unified_account=unified)
    monkeypatch.setattr(mod,'_credential_fingerprint',lambda c:'b'*64)
    monkeypatch.setattr(mod,'Path',lambda p:SimpleNamespace(read_text=lambda:slot))
    profile=dict(source_version=mod.VERSION,account_id='default',credential_fingerprint='b'*64,
        guard_files=mod.profile_fingerprint(mod.ROOT),host_boot_id=slot,release_sha='a'*40,
        installation_baseline_digest='a'*64,daemon_epoch='c'*64,reviewed_by='unit-reviewer',account_mode=mode)
    profile['profile_hash']=mod.profile_digest(profile)
    row=dict(profile=profile,profile_kind='capture_boundary',profile_owner='postgres',profile_hash=profile['profile_hash'])
    if valid:
        mod._validate_profile(row,client)
    else:
        with pytest.raises(LocalOrderValidationError,match='profile_identity'):
            mod._validate_profile(row,client)


@pytest_asyncio.fixture
async def runtime_db(protocol_db,monkeypatch):
    from strategies.hrs import entry_protocol_runtime as mod
    conn,boundary=protocol_db
    await admit(conn,boundary)
    async def role(c):await c.execute('SET ROLE trading_user')
    pool=await asyncpg.create_pool(DSN,min_size=1,max_size=3,setup=role)
    monkeypatch.setattr(mod,'_claims',{})
    monkeypatch.setattr(mod,'_locks',{})
    monkeypatch.setattr(mod,'_validate_profile',lambda *args:None)
    monkeypatch.setattr(mod,'_credential_fingerprint',lambda c:'b'*64)
    client=SimpleNamespace(entry_capture_account_id='default',
        entry_capture_slot='11111111-1111-4111-8111-111111111111',_api_key='test-key')
    evidence_pool=await asyncpg.create_pool(DSN,min_size=1,max_size=2,setup=role)
    async def fetch_one(sql,*args):
        async with evidence_pool.acquire() as c:return await c.fetchrow(sql,*args)
    evidence=SimpleNamespace(pool=evidence_pool,fetch_one=fetch_one)
    try:yield mod,SimpleNamespace(pool=pool,entry_protocol_db=evidence),client,conn,boundary
    finally:
        await evidence_pool.close()
        await pool.close()


@pytest.mark.asyncio
async def test_claim_is_visible_to_other_connection_before_return_and_reused_only_in_process(runtime_db):
    mod,db,client,conn,_=runtime_db
    first,second=await asyncio.gather(mod.runtime_claim(db,client),mod.runtime_claim(db,client))
    assert first['boot_id']==second['boot_id']
    assert first['generation']==1
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1
    assert mod.runtime_receipt_valid(first,client) is True


@pytest.mark.asyncio
async def test_second_process_cannot_adopt_even_existing_same_boot_claim(runtime_db,monkeypatch):
    mod,db,client,conn,_=runtime_db
    await mod.runtime_claim(db,client)
    monkeypatch.setattr(mod,'_claims',{})
    with pytest.raises(LocalOrderValidationError,match='boot'):
        await mod.runtime_claim(db,client)
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1


@pytest.mark.asyncio
async def test_generation_change_fences_live_process_and_issued_receipt(runtime_db):
    mod,db,client,conn,boundary=runtime_db
    first=await mod.runtime_claim(db,client)
    async with conn.transaction():
        await conn.execute('SET LOCAL ROLE entry_protocol_reviewer')
        await conn.execute("""INSERT INTO trading.entry_protocol_runtime_event
         (account_id,slot_id,generation,kind,event_time,event_key,payload)
         VALUES('default','11111111-1111-4111-8111-111111111111',1,'stopped',clock_timestamp()-interval '2 seconds',$1,$2::jsonb)""",
         'e'*64,'{"container_id":"'+('c'*64)+'","restart_disabled":true}')
    await admit(conn,boundary,2)
    with pytest.raises(LocalOrderValidationError,match='rearmed|generation'):
        await mod.runtime_claim(db,client)
    assert mod.runtime_receipt_valid(first,client) is False
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1


@pytest.mark.asyncio
async def test_profile_failure_never_claims_boot(runtime_db,monkeypatch):
    mod,db,client,conn,_=runtime_db
    def reject(*args):raise LocalOrderValidationError('profile mismatch')
    monkeypatch.setattr(mod,'_validate_profile',reject)
    with pytest.raises(LocalOrderValidationError,match='profile'):
        await mod.runtime_claim(db,client)
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==0


@pytest.mark.asyncio
async def test_wrong_credential_never_claims_boot(runtime_db,monkeypatch):
    mod,db,client,conn,_=runtime_db
    monkeypatch.setattr(mod,'_credential_fingerprint',lambda c:'f'*64)
    with pytest.raises(LocalOrderValidationError,match='credential'):
        await mod.runtime_claim(db,client)
    assert await conn.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==0


@pytest.mark.asyncio
async def test_saturated_policy_pool_does_not_block_boot_capture_or_committed_transport(runtime_db):
    from contextlib import AsyncExitStack
    import json
    from strategies.hrs import entry_capture
    mod,db,client,observer,_=runtime_db
    await observer.execute('ALTER TABLE trading.entry_risk_reservation ADD COLUMN price numeric, ADD COLUMN revision bigint')
    geometry=dict(entry_side='SELL',entry_protocol_slot=client.entry_capture_slot,
                  entry_protocol_version=entry_capture.VERSION)
    await observer.execute("""INSERT INTO trading.entry_risk_reservation
      (client_order_id,account_id,strategy_id,symbol,quantity,price,revision,state,geometry)
      VALUES('risk_saturated','default','hrs','ETHUSDT',1,100,7,'reserved',$1::jsonb)""",json.dumps(geometry))
    row=dict(await observer.fetchrow("UPDATE trading.entry_risk_reservation SET state='submitting' WHERE client_order_id='risk_saturated' RETURNING *"))
    async def admitted():
        async with entry_capture.capture_entry(db,client,row,side='SELL',order_type='LIMIT') as receipt:
            saved=await observer.fetchrow("SELECT * FROM trading.entry_protocol_transport_receipt WHERE client_order_id='risk_saturated'")
            assert saved is not None and str(saved['receipt_id'])==receipt.proof['receipt_id']
            assert str(saved['boot_id'])==receipt.claim['boot_id']
            assert await observer.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1
            assert saved['intent_fact_id']==await observer.fetchval("SELECT id FROM trading.entry_activity_source_fact WHERE kind='intent_state' AND payload->>'client_order_id'='risk_saturated'")
            entry_capture.enforce_transport(client,'POST','/fapi/v1/order',dict(symbol='ETHUSDT',side='SELL',quantity='1',price='100',type='LIMIT',newClientOrderId='risk_saturated'))
        with pytest.raises(LocalOrderValidationError,match='transport_already_admitted'):
            async with entry_capture.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
                pytest.fail('duplicate transport admitted')
    async with AsyncExitStack() as stack:
        connections=[await stack.enter_async_context(db.pool.acquire()) for _ in range(3)]
        await stack.enter_async_context(connections[0].transaction())
        await connections[0].execute("SELECT pg_advisory_xact_lock(hashtextextended('test-policy-account-lock',0))")
        await asyncio.wait_for(admitted(),timeout=2)


@pytest.mark.asyncio
async def test_missing_or_shared_evidence_storage_denies_without_acquiring_policy_pool(runtime_db):
    mod,db,client,_,_=runtime_db
    for invalid in (SimpleNamespace(pool=db.pool),SimpleNamespace(pool=db.pool,entry_protocol_db=db)):
        with pytest.raises(LocalOrderValidationError,match='independent_storage_required'):
            await mod.runtime_claim(invalid,client)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',[OSError('temporary network loss'),asyncpg.ConnectionDoesNotExistError('connection lost')])
async def test_transient_storage_failure_denies_one_call_then_reaudits_own_committed_boot(runtime_db,monkeypatch,failure):
    from contextlib import asynccontextmanager
    mod,db,client,observer,_=runtime_db
    first=await mod.runtime_claim(db,client)
    original=db.entry_protocol_db.pool
    @asynccontextmanager
    async def unavailable():
        raise failure
        yield
    db.entry_protocol_db.pool=SimpleNamespace(acquire=unavailable)
    with pytest.raises(LocalOrderValidationError,match='storage_unavailable'):
        await mod.runtime_claim(db,client)
    db.entry_protocol_db.pool=original
    checked=[]
    monkeypatch.setattr(mod,'_validate_profile',lambda *args:checked.append(True))
    recovered=await mod.runtime_claim(db,client)
    assert checked==[True],'recovery must revalidate instead of trusting cached permission'
    assert recovered['fence'] is first['fence']
    assert recovered['boot_id']==first['boot_id']
    assert mod.runtime_receipt_valid(recovered,client) is True
    assert await observer.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1


@pytest.mark.asyncio
async def test_explicit_profile_failure_permanently_fences_previous_receipt_after_storage_recovers(runtime_db,monkeypatch):
    mod,db,client,observer,_=runtime_db
    first=await mod.runtime_claim(db,client)
    def invalid(*args):raise LocalOrderValidationError('profile mismatch')
    monkeypatch.setattr(mod,'_validate_profile',invalid)
    with pytest.raises(LocalOrderValidationError,match='profile mismatch'):
        await mod.runtime_claim(db,client)
    assert not mod.runtime_receipt_valid(first,client)
    monkeypatch.setattr(mod,'_validate_profile',lambda *args:None)
    with pytest.raises(LocalOrderValidationError,match='rearmed_while_process_alive'):
        await mod.runtime_claim(db,client)
    assert await observer.fetchval('SELECT count(*) FROM trading.entry_protocol_boot_claim')==1
