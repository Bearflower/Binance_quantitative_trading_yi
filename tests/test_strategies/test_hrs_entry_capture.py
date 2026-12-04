"""HRS entry admission tested at the real pre-await transport boundary."""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from shared.binance_api import BinanceClient, LocalOrderValidationError
from strategies.hrs.api_client import HrsBinanceClient


def order(**updates):
    return dict(symbol='ETHUSDT', side='SELL', quantity='1', type='LIMIT',
                price='100', newClientOrderId='risk_test', **updates)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('HRS_ENTRY_PROTOCOL_SLOT', 'hrs-main')
    return HrsBinanceClient('test', 'secret', use_unified_account=False)


@pytest.fixture
def capture(monkeypatch, client):
    from strategies.hrs import entry_capture as mod
    row = dict(account_id='default', strategy_id='hrs', client_order_id='risk_test',
               symbol='ETHUSDT', quantity='1', price='100', revision=7, state='submitting',
               geometry=dict(entry_side='SELL', entry_protocol_slot='hrs-main', entry_protocol_version=mod.VERSION))
    fact = dict(id=12, account_id='default', kind='intent_state', payload=copy.deepcopy(row),
                created_by='postgres', capture_owner='postgres', capture_healthy=True)
    db = SimpleNamespace(fetch_one=AsyncMock(return_value=fact))
    db.entry_protocol_db = SimpleNamespace(fetch_one=db.fetch_one)
    monkeypatch.setattr(mod, 'runtime_claim', AsyncMock(return_value=dict(account_id='default', slot_id='hrs-main',
        generation=1, boot_id='boot', admission_id='admission', profile_hash='a'*64)))
    monkeypatch.setattr(mod, 'persist_transport_receipt', AsyncMock(return_value=dict(
        receipt_id='11111111-1111-1111-1111-111111111111', admitted_at='2026-12-04T00:00:00Z')), raising=False)
    monkeypatch.setattr(mod, 'runtime_receipt_valid', lambda claim, client: True, raising=False)
    return mod, db, row, fact


@pytest.mark.asyncio
async def test_unreserved_entry_denied_before_even_session_initialization(client, monkeypatch):
    client._init_session = AsyncMock()
    with pytest.raises(LocalOrderValidationError):
        await client._request_once('POST', '/fapi/v1/order', order())
    client._init_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_receipt_works_once_and_clones_before_base_await(client, capture, monkeypatch):
    mod, db, row, _ = capture
    entered, resume = asyncio.Event(), asyncio.Event()
    original = order()
    async def base(self, method, endpoint, params, signed):
        entered.set()
        await resume.wait()
        assert params['quantity'] == '1'
        return {'orderId': 1}
    monkeypatch.setattr(BinanceClient, '_request_once', base)
    async def mutate():
        await entered.wait()
        original['quantity'] = '900'
        resume.set()
    task = asyncio.create_task(mutate())
    async with mod.capture_entry(db, client, row, side='SELL', order_type='LIMIT'):
        assert await client._request_once('POST', '/fapi/v1/order', original) == {'orderId': 1}
        with pytest.raises(LocalOrderValidationError):
            await client._request_once('POST', '/fapi/v1/order', order())
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('side','BUY'),('quantity','2'),('price','101'),('type','MARKET'),
                                        ('symbol','BTCUSDT'),('newClientOrderId','other')])
async def test_receipt_binds_wire_geometry(client, capture, monkeypatch, field, value):
    mod, db, row, _ = capture
    base = AsyncMock()
    monkeypatch.setattr(BinanceClient, '_request_once', base)
    async with mod.capture_entry(db, client, row, side='SELL', order_type='LIMIT'):
        params=order(); params[field]=value
        with pytest.raises(LocalOrderValidationError):
            await client._request_once('POST','/fapi/v1/order',params)
    base.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_task_wrong_client_expired_context_denied(client, capture, monkeypatch):
    mod, db, row, _ = capture
    monkeypatch.setattr(BinanceClient, '_request_once', AsyncMock())
    other=HrsBinanceClient('test','secret',use_unified_account=False)
    async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
        with pytest.raises(LocalOrderValidationError):
            await asyncio.create_task(client._request_once('POST','/fapi/v1/order',order()))
        with pytest.raises(LocalOrderValidationError):
            await other._request_once('POST','/fapi/v1/order',order())
    with pytest.raises(LocalOrderValidationError):
        await client._request_once('POST','/fapi/v1/order',order())


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['absent','owner','audit','state','geometry','account','revision','slot'])
async def test_bad_authoritative_capture_never_admits(client,capture,change):
    mod,db,row,fact=capture
    if change=='absent': db.fetch_one.return_value=None
    elif change=='owner': fact['created_by']='trading_user'
    elif change=='audit': fact['capture_healthy']=False
    elif change=='state': fact['payload']['state']='reserved'
    elif change=='geometry': fact['payload']['geometry']['entry_side']='BUY'
    elif change=='account': client.entry_capture_account_id='other'
    elif change=='revision': fact['payload']['revision']=8
    elif change=='slot': client.entry_capture_slot=None
    with pytest.raises(LocalOrderValidationError):
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            pytest.fail('admitted bad capture')


@pytest.mark.asyncio
@pytest.mark.parametrize('method,endpoint,params', [
    ('GET','/fapi/v1/openOrders',{}),('DELETE','/fapi/v1/order',{}),
    ('POST','/fapi/v1/leverage',{'symbol':'ETHUSDT','leverage':2}),
    ('POST','/fapi/v1/order',dict(symbol='ETHUSDT',side='BUY',quantity='1',type='MARKET',reduceOnly='true')),
    ('POST','/papi/v1/um/algo/order',dict(symbol='ETHUSDT',side='BUY',quantity='1',type='STOP_MARKET',reduceOnly=True)),
    ('POST','/fapi/v1/algoOrder',dict(symbol='ETHUSDT',side='BUY',type='STOP_MARKET',closePosition='true')),
])
async def test_protection_reads_cancels_and_settings_survive(client,monkeypatch,method,endpoint,params):
    base=AsyncMock(return_value={}); monkeypatch.setattr(BinanceClient,'_request_once',base)
    await client._request_once(method,endpoint,params)
    base.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('method,endpoint,params', [
    ('POST','/fapi/v1/order',dict(order(),reduceOnly='yes')),
    ('POST','/fapi/v1/order',dict(order(),reduceOnly='true',closePosition='true')),
    ('POST','/fapi/v1/order',dict(order(),closePosition='true')),
    ('POST','/fapi/v1/algoOrder',order()),
    ('POST','/fapi/v1/batchOrders',{'batchOrders':'[]'}),
    ('PUT','/fapi/v1/order',order()),('POST','/fapi/v1/unknown',{}),
])
async def test_unsupported_writes_and_malformed_protection_denied(client,monkeypatch,method,endpoint,params):
    base=AsyncMock(); monkeypatch.setattr(BinanceClient,'_request_once',base)
    with pytest.raises(LocalOrderValidationError): await client._request_once(method,endpoint,params)
    base.assert_not_awaited()


@pytest.mark.asyncio
async def test_denial_marks_shared_submission_attempt_unsent(client):
    from shared.order_submission_authorization import bind_submission_authorization
    with bind_submission_authorization(AsyncMock()) as attempt:
        with pytest.raises(LocalOrderValidationError):
            await client._request_once('POST','/fapi/v1/order',order())
        assert attempt.denied_before_transport
        assert not attempt.transport_started


@pytest.mark.asyncio
async def test_capture_database_failure_is_local_and_marks_unsent(client, capture):
    from shared.order_submission_authorization import bind_submission_authorization
    mod, db, row, _ = capture
    db.fetch_one.side_effect = RuntimeError('database offline')
    with bind_submission_authorization(AsyncMock()) as attempt:
        with pytest.raises(LocalOrderValidationError, match='persistence_unavailable'):
            async with mod.capture_entry(db, client, row, side='SELL', order_type='LIMIT'):
                pytest.fail('admitted failed persistence')
        assert attempt.denied_before_transport


@pytest.mark.asyncio
async def test_runtime_admission_denial_never_reads_capture_or_submits(client, capture, monkeypatch):
    mod, db, row, _ = capture
    monkeypatch.setattr(mod,'runtime_claim',AsyncMock(side_effect=LocalOrderValidationError('boot revoked')))
    with pytest.raises(LocalOrderValidationError,match='boot revoked'):
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            pytest.fail('admitted revoked runtime')
    db.fetch_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_transport_preserves_final_policy_authorization(client,capture):
    from shared.order_submission_authorization import bind_submission_authorization
    from tests.test_strategies.test_hrs_api_client import Response, responses
    mod,db,row,_=capture
    client._init_session=AsyncMock()
    client.session=SimpleNamespace(request=None)
    calls=responses(client,[Response(200,data={'orderId':1})])
    final=AsyncMock(side_effect=LocalOrderValidationError('late policy revoked'))
    with bind_submission_authorization(final) as attempt:
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            with pytest.raises(LocalOrderValidationError,match='late policy revoked'):
                await client._request_once('POST','/fapi/v1/order',order())
        assert attempt.denied_before_transport and not attempt.transport_started
    assert calls==[]
    final.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_authorized_transport_marks_started_and_sends_once(client,capture):
    from shared.order_submission_authorization import bind_submission_authorization
    from tests.test_strategies.test_hrs_api_client import Response, responses
    mod,db,row,_=capture
    client._init_session=AsyncMock()
    client.session=SimpleNamespace(request=None)
    calls=responses(client,[Response(200,data={'orderId':1})])
    final=AsyncMock()
    with bind_submission_authorization(final) as attempt:
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            await client._request_once('POST','/fapi/v1/order',order())
        assert attempt.transport_started and not attempt.denied_before_transport
    assert len(calls)==1
    final.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_slot_denies_reservation_before_claim(monkeypatch):
    from tests.test_strategies.test_hrs_admission_wiring import prepared
    obj,decision,seen,_,_,_=prepared(monkeypatch)
    obj.binance_client.entry_capture_slot=None
    assert await obj._reserve_hrs_entry(dict(symbol='ETHUSDT',signal_id=1,direction='long'),decision,100,1000) is None
    assert not seen


# Reuse the isolated, localhost-only PostgreSQL fixture; never production.
from tests.test_allocation_remediation.test_activity_evidence import pg_activity, MIGRATION


@pytest.mark.asyncio
@pytest.mark.parametrize('disabled', [None, 'entry_activity_capture_intent',
    'entry_activity_source_fact_immutable','entry_activity_source_fact_no_truncate',
    'entry_activity_source_guard'])
async def test_actual_postgres_capture_requires_every_enabled_catalog_guard(client,capture,pg_activity,disabled):
    import json
    mod,_,_,_=capture
    conn=pg_activity
    await conn.execute('ALTER TABLE trading.entry_risk_reservation ADD COLUMN price numeric, ADD COLUMN revision bigint')
    await conn.execute(MIGRATION.read_text())
    geometry=dict(entry_side='SELL',entry_protocol_slot='hrs-main',entry_protocol_version=mod.VERSION)
    await conn.execute('''INSERT INTO trading.entry_risk_reservation
      (client_order_id,account_id,strategy_id,symbol,quantity,price,revision,state,geometry)
      VALUES('risk_test','default','hrs','ETHUSDT',1,100,7,'reserved',$1::jsonb)''',json.dumps(geometry))
    row=dict(await conn.fetchrow("UPDATE trading.entry_risk_reservation SET state='submitting' WHERE client_order_id='risk_test' RETURNING *"))
    db=SimpleNamespace(entry_protocol_db=SimpleNamespace(fetch_one=conn.fetchrow))
    if disabled:
        table='entry_risk_reservation' if disabled=='entry_activity_capture_intent' else 'entry_activity_source_fact'
        await conn.execute(f'ALTER TABLE trading.{table} DISABLE TRIGGER {disabled}')
    await conn.execute('SET ROLE trading_user')
    if disabled:
        with pytest.raises(LocalOrderValidationError,match='capture_source_unproven'):
            async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
                pytest.fail('missing catalog guard admitted')
    else:
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            mod.enforce_transport(client,'POST','/fapi/v1/order',order())
        source=await conn.fetchrow(mod.CAPTURE_SELECT,'default','risk_test')
        assert source['created_by']==source['capture_owner']=='postgres'


@pytest.mark.asyncio
async def test_durable_transport_receipt_commits_before_scope_and_http(client,capture,monkeypatch):
    mod,db,row,fact=capture
    events=[]
    async def persisted(db_arg,client_arg,row_arg,claim_arg,source_arg,**kwargs):
        assert db_arg is db and client_arg is client
        assert row_arg==row and source_arg==fact
        assert kwargs==dict(side='SELL',order_type='LIMIT')
        events.append('committed')
        return dict(receipt_id='11111111-1111-1111-1111-111111111111')
    monkeypatch.setattr(mod,'persist_transport_receipt',persisted)
    async def transport(*args,**kwargs):
        assert events==['committed']
        events.append('http')
        return {}
    monkeypatch.setattr(BinanceClient,'_request_once',transport)
    async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT') as receipt:
        assert receipt.proof['receipt_id']=='11111111-1111-1111-1111-111111111111'
        assert receipt.claim['slot_id']=='hrs-main'
        await client._request_once('POST','/fapi/v1/order',order())
    assert events==['committed','http']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',[RuntimeError('commit failed'),LocalOrderValidationError('duplicate receipt')])
async def test_durable_transport_receipt_failure_marks_unsent_and_never_http(client,capture,monkeypatch,failure):
    from shared.order_submission_authorization import bind_submission_authorization
    mod,db,row,_=capture
    monkeypatch.setattr(mod,'persist_transport_receipt',AsyncMock(side_effect=failure))
    base=AsyncMock();monkeypatch.setattr(BinanceClient,'_request_once',base)
    with bind_submission_authorization(AsyncMock()) as attempt:
        with pytest.raises(LocalOrderValidationError):
            async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
                await client._request_once('POST','/fapi/v1/order',order())
        assert attempt.denied_before_transport and not attempt.transport_started
    base.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('method,endpoint',[('POST','/fapi/v1/listenKey'),('PUT','/fapi/v1/listenKey'),
    ('POST','/papi/v1/listenKey'),('PUT','/papi/v1/listenKey')])
async def test_exact_listen_key_lifecycle_is_non_entry_control(client,monkeypatch,method,endpoint):
    base=AsyncMock(return_value={});monkeypatch.setattr(BinanceClient,'_request_once',base)
    await client._request_once(method,endpoint,{})
    base.assert_awaited_once()


@pytest.mark.asyncio
async def test_fenced_runtime_receipt_denied_before_preparation(client,capture,monkeypatch):
    mod,db,row,_=capture
    base=AsyncMock();monkeypatch.setattr(BinanceClient,'_request_once',base)
    async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
        monkeypatch.setattr(mod,'runtime_receipt_valid',lambda claim,client:False)
        with pytest.raises(LocalOrderValidationError,match='runtime_fenced'):
            await client._request_once('POST','/fapi/v1/order',order())
    base.assert_not_awaited()


@pytest.mark.asyncio
async def test_capture_requires_explicit_independent_evidence_database(client,capture):
    mod,db,row,_=capture
    del db.entry_protocol_db
    with pytest.raises(LocalOrderValidationError,match='independent_storage_required'):
        async with mod.capture_entry(db,client,row,side='SELL',order_type='LIMIT'):
            pytest.fail('business database fallback admitted')
    db.fetch_one.assert_not_awaited()
    mod.persist_transport_receipt.assert_not_awaited()
