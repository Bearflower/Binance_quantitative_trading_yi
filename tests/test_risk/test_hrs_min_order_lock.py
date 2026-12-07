"""Floor sizing is refined inside the existing real-PG account lock."""
import asyncio,json
from dataclasses import replace, asdict
from datetime import timedelta, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from shared.entry_risk_policy import EntryDenied, RiskPolicyStore, SizedEntry
from strategies.hrs.risk_budget import FLOOR, assess_entry
from strategies.hrs.equity_evidence import canonical
from tests.test_risk.test_hrs_scoped_slots import runtime, pytestmark


def plan(allocation='1000'):
    return assess_entry(allocation=D(allocation),entry_price=D(100),stop_price=D(99),direction='long',existing_open_risk=D(0),leverage=D(10),remaining_margin=D(500),qty_step=D('.1'),min_qty=D('.1'),min_notional=D(5),fee_rate=D('.0005'),pressure_slippage=D('.02'),take_profit_prices=(D(105),D(110)),budget_version=FLOOR,drawdown_risk_limit=D(300))


def proposal(decision):
    return SizedEntry(decision.quantity,decision.quantity,D(100),D(10),decision.quantity*10,decision.worst_loss,decision.worst_loss,decision.exit_ratios),dict(hrs_risk_budget_version=FLOOR,hrs_budget_inputs=json.loads(json.dumps(decision.budget_inputs,default=str)),hrs_budget_decision=json.loads(json.dumps(asdict(decision),default=str)),hrs_budget_source='hrs_live_assessor_v1')


@pytest.mark.asyncio
async def test_raw_live_dataclass_survives_pg_context_replay_and_authorization(runtime,monkeypatch):
    from shared.entry_risk_policy import entry_allowed, _validate_hrs_floor_context
    r=runtime;snapshot=await enable(r);initial=plan();sized,geometry=proposal(initial)
    # strategy.py passes the assessor's raw decision, not a pre-serialized dict.
    geometry.update(hrs_budget_decision=initial,hrs_budget_inputs=initial.budget_inputs)
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    row=await r.admin.fetchrow('SELECT * FROM trading.entry_risk_reservation WHERE client_order_id=$1',client)
    saved=json.loads(row['geometry'])
    assert isinstance(saved['hrs_budget_context']['planned_budget_decision'],dict)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    _validate_hrs_floor_context(saved,decision,row)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert await entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


async def enable(r):
    await r.admin.execute("""INSERT INTO trading.strategy_risk_policy(account_id,strategy_id,revision,effective_at,expires_at,mode,allow_add,multiplier,ratio_cap,entry_ceiling,reason,created_at) SELECT account_id,strategy_id,2,effective_at,expires_at,mode,allow_add,multiplier,ratio_cap,entry_ceiling,$1,created_at FROM trading.strategy_risk_policy WHERE revision=1""",json.dumps({'hrs_risk_budget_version':FLOOR}))
    await r.admin.execute("UPDATE trading.strategy_risk_active SET revision=2")
    from pathlib import Path
    await r.admin.execute('CREATE SCHEMA IF NOT EXISTS hrs; GRANT USAGE ON SCHEMA hrs TO trading_user')
    await r.admin.execute(Path('database/postgres/migrations/2026-11-17-hrs-decision-evidence.sql').read_text())
    # Existing ownership fixture has deliberately minimal local state. Supply real
    # protection for the new risk proof in both the authorized parent and snapshot.
    r.payload['capture']['local']['WLDUSDT'].update(entry_price='10',risk_stop_price='9.9',algo_ids={'sl':123})
    encoded,digest=canonical(r.payload)
    await r.admin.execute('INSERT INTO trading.hrs_equity_evidence VALUES($1,$2,$3,$4,$4,$5::jsonb) ON CONFLICT DO NOTHING','test',digest,'seg',r.at,encoded)
    await r.admin.execute('UPDATE trading.strategy_equity_gate SET evidence_sha256=$1,policy_revision=2',digest)
    async def snapshot(margin=100):
        # Publish the requested true all-account margin in the raw immutable
        # inventory. Legacy scoped-slot fixtures retain their original behavior.
        other=sum((abs(D(row['positionAmt']))*D(row['markPrice'])/D(row['leverage'])
                   for row in r.inventory if row['symbol']!='BNBUSDT'),D(0))
        foreign=next(row for row in r.inventory if row['symbol']=='BNBUSDT')
        foreign['markPrice']=str((D(margin)-other)*D(foreign['leverage'])/abs(D(foreign['positionAmt'])))
        encoded,digest=canonical(r.payload)
        await r.admin.execute('INSERT INTO trading.hrs_equity_evidence VALUES($1,$2,$3,$4,$4,$5::jsonb) ON CONFLICT DO NOTHING','test',digest,'seg',r.at,encoded)
        await r.admin.execute('UPDATE trading.strategy_equity_gate SET evidence_sha256=$1',digest)
        base=await r.snapshot(margin=margin)
        base.slot_evidence['local'].update(r.payload['capture']['local'])
        return await attach_financial_receipt(r, base)
    return snapshot


async def attach_financial_receipt(r, base, *, symbol='A', signal_id='a', **overrides):
    from strategies.hrs.decision_capture import DecisionRecorder, canonical_payload
    class FixtureWriter:
        # Only test data uses the local administrator; runtime uses independent writer.
        async def execute(self, *args): return await r.admin.execute(*args)
        async def fetch_all(self, *args): return await r.admin.fetch(*args)
    now=datetime.now(timezone.utc)
    payload=dict(stage='reservation_inventory', account_id='test', signal_id=str(signal_id),
        exchange_positions=base.slot_evidence['inventory'], slot_scope=base.slot_scope,
        slot_inputs=base.slot_evidence, account_equity=base.equity,
        effective_allocation=base.allocation, observed_at=now)
    payload.update(overrides)
    recorder=DecisionRecorder(FixtureWriter())
    identity=await recorder.record(recorder.run_id,'entry_stage_inputs',payload,
        as_of=now,available_at=now,symbol=symbol)
    receipt=dict(evidence_id=identity,run_id=recorder.run_id,payload_sha256=canonical_payload(payload)[1],
        event_time=now.isoformat(),available_at=now.isoformat())
    return replace(base,financial_receipt=receipt)


@pytest.mark.asyncio
async def test_fresh_marks_with_unchanged_inventory_are_accepted_from_actual_receipt(runtime,monkeypatch):
    from shared.entry_risk_policy import entry_allowed
    from strategies.hrs.entry_occupancy import capture_hrs_slot_inputs
    import copy
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():
        base=await original()
        current=copy.deepcopy(base.slot_evidence['inventory'])
        current[0]['markPrice']='10.25'
        inputs=capture_hrs_slot_inputs(inventory=current,independent=current,
            local=base.slot_evidence['local'],observed_at=datetime.now(timezone.utc))
        return await attach_financial_receipt(r,replace(base,account_margin=base.account_margin+D('.7'),slot_evidence=inputs))
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert await entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
async def test_locked_allocation_reduces_quantity_and_persists_recomputed_inputs(runtime):
    r=runtime;snapshot=await enable(r);initial=plan();sized,geometry=proposal(initial)
    await r.admin.execute("UPDATE public.capital_allocation SET entries='[{\"strategy_id\":\"hrs\",\"allocated_amount\":240}]'")
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    row=await r.admin.fetchrow('SELECT * FROM trading.entry_risk_reservation WHERE client_order_id=$1',client)
    decision=r.store.reservation_audit['risk_decision']
    assert decision.quantity<initial.quantity and row['quantity']==decision.quantity
    assert row['pressure_risk']==decision.worst_loss
    saved=json.loads(row['geometry'])
    assert D(saved['hrs_budget_inputs']['allocation'])==240
    assert saved['hrs_budget_context']['checked_at']==saved['slot_context']['checked_at']
    assert saved['hrs_budget_context']['local_risk_by_symbol']['WLDUSDT']


@pytest.mark.asyncio
async def test_floor_requires_active_opt_in_and_scoped_snapshot(runtime):
    r=runtime;sized,geometry=proposal(plan())
    with pytest.raises(EntryDenied):await r.store.reserve('hrs','A','a',sized,1,r.snapshot,geometry=geometry)
    snapshot=await enable(r)
    async def legacy():return D(100),D(10000),D(1000)
    with pytest.raises(EntryDenied):await r.store.reserve('hrs','A','b',sized,2,legacy,geometry=geometry)
    assert await r.admin.fetchval('SELECT count(*) FROM trading.entry_risk_reservation')==0


@pytest.mark.asyncio
async def test_pending_pressure_deduplicates_live_symbol_and_concurrency_refines(runtime):
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state,pressure_risk,updated_at) VALUES('held','test','hrs',1,'WLDUSDT',28,28,10,10,28,'submitting',1,$1)",r.at-timedelta(seconds=1))
    stores=[RiskPolicyStore(SimpleNamespace(pool=r.pool),'test') for _ in range(3)]
    captured=[await attach_financial_receipt(r,await snapshot(),symbol=sym,signal_id=sym) for sym in ('A','B','C')]
    async def fixed(i):return captured[i]
    results=await asyncio.gather(*(s.reserve('hrs',sym,sym,sized,2,lambda i=i:fixed(i),geometry=geometry) for i,(s,sym) in enumerate(zip(stores,['A','B','C']))),return_exceptions=True)
    assert sum(isinstance(x,str) for x in results)==2, [str(x) for x in results]
    for store,result in zip(stores,results):
        if isinstance(result,Exception):continue
        audit=store.reservation_audit
        context=audit['budget_context']
        assert D(context['open_risk_by_symbol']['WLDUSDT'])==D(context['local_risk_by_symbol']['WLDUSDT'])
        assert audit['risk_decision'].quantity<=sized.quantity
        assert D(context['existing_open_risk'])==sum(map(D,context['open_risk_by_symbol'].values()))


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['quantity','risk','inputs','version','unknown_pressure','margin','audit_extra','audit_nonboolean'])
async def test_tampered_or_unsafe_floor_is_denied_without_success_audit(runtime,change):
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    if change=='quantity':sized=replace(sized,quantity=sized.quantity+D('.1'))
    if change=='risk':sized=replace(sized,risk=D('.01'))
    if change=='inputs':geometry['hrs_budget_inputs']=dict(geometry['hrs_budget_inputs'],single_risk_ratio='.02')
    if change=='version':geometry['hrs_risk_budget_version']='unknown'
    if change=='audit_extra':geometry['hrs_budget_decision']['undeclared_limit']='100'
    if change=='audit_nonboolean':geometry['hrs_budget_decision']['allowed']=1
    if change=='unknown_pressure':
        await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state) VALUES('unknown','test','hrs',1,'B',1,1,100,10,10,'reserved')")
    if change=='margin':
        original=snapshot
        async def snapshot():return await original(margin=D("499.5"))
    with pytest.raises(EntryDenied):await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    assert r.store.reservation_audit is None
    assert await r.admin.fetchval("SELECT count(*) FROM trading.entry_risk_reservation WHERE symbol='A'")==0


@pytest.mark.asyncio
async def test_floor_final_authorization_binds_current_durable_geometry(runtime,monkeypatch):
    import shared.entry_risk_policy as p
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    obj=SimpleNamespace(db=SimpleNamespace(pool=r.pool))
    assert await p.entry_allowed(obj,'hrs',risk_decision=decision,quantity=decision.quantity)
    assert not await p.entry_allowed(obj,'hrs',risk_decision=replace(decision,quantity=decision.quantity+D('.1')),quantity=decision.quantity+D('.1'))
    await r.admin.execute("UPDATE trading.entry_risk_reservation SET geometry=jsonb_set(geometry,'{hrs_budget_context}','{}'::jsonb) WHERE client_order_id=$1",client)
    assert not await p.entry_allowed(obj,'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
async def test_floor_commit_failure_has_no_success_audit(runtime):
    import asyncpg
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    await r.admin.execute("""CREATE FUNCTION trading.reject_floor_commit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'floor deferred commit failure'; END $$;
        CREATE CONSTRAINT TRIGGER reject_floor_commit AFTER INSERT ON trading.entry_risk_reservation
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION trading.reject_floor_commit()""")
    with pytest.raises(asyncpg.RaiseError,match='floor deferred commit failure'):
        await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    assert r.store.reservation_audit is None
    assert await r.admin.fetchval('SELECT count(*) FROM trading.entry_risk_reservation')==0


@pytest.mark.asyncio
async def test_floor_policy_revision_change_rejects_preplan(runtime):
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    with pytest.raises(EntryDenied,match='policy changed'):
        await r.store.reserve('hrs','A','a',sized,1,snapshot,geometry=geometry)
    assert r.store.reservation_audit is None


@pytest.mark.asyncio
@pytest.mark.parametrize('unsafe',['zero_pressure','zero_margin','weaker_pressure','no_protection'])
async def test_floor_requires_known_risk_pressure_protection_and_physical_margin(runtime,unsafe):
    r=runtime;snapshot=await enable(r);decision=plan()
    if unsafe=='weaker_pressure':
        from strategies.hrs.risk_budget import assess_budget_inputs
        decision=assess_budget_inputs(dict(decision.budget_inputs,pressure_slippage=D(0),fee_rate=D(0)))
    sized,geometry=proposal(decision)
    if unsafe=='zero_pressure':
        await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state,pressure_risk) VALUES('zero','test','hrs',2,'B',1,1,100,10,10,'reserved',0)")
    if unsafe=='zero_margin':
        original=snapshot
        async def snapshot():return await original(margin=500)
    if unsafe=='no_protection':
        original=snapshot
        async def snapshot():
            base=await original()
            base.slot_evidence['local']['WLDUSDT']['algo_ids']={}
            return base
    with pytest.raises(EntryDenied) as caught:await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    if unsafe=='zero_margin':assert caught.value.reason_code=='minimum_order_exceeds_margin'
    assert r.store.reservation_audit is None


@pytest.mark.asyncio
async def test_locked_pending_risk_shrinks_candidate_to_remaining_portfolio_budget(runtime):
    r=runtime;snapshot=await enable(r);initial=plan();sized,geometry=proposal(initial)
    await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state,pressure_risk) VALUES('pending','test','hrs',2,'B',1,1,100,10,10,'reserved',28)")
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    audit=r.store.reservation_audit
    refined=audit['risk_decision']
    assert refined.quantity<initial.quantity
    assert D(audit['budget_context']['existing_open_risk'])==D(28)+D(audit['budget_context']['local_risk_by_symbol']['WLDUSDT'])
    assert refined.quantity==refined.minimum_quantity
    assert refined.worst_loss<=refined.risk_limit
    assert await r.admin.fetchval('SELECT quantity FROM trading.entry_risk_reservation WHERE client_order_id=$1',client)==refined.quantity


@pytest.mark.asyncio
async def test_allocation_change_after_snapshot_is_rechecked_under_account_lock(runtime):
    r=runtime;snapshot=await enable(r);initial=plan();sized,geometry=proposal(initial)
    earlier=await snapshot()
    tx=r.admin.transaction();await tx.start()
    await r.admin.execute("SELECT pg_advisory_xact_lock(hashtextextended('test',7183))")
    started=asyncio.Event()
    async def fixed():started.set();return earlier
    task=asyncio.create_task(r.store.reserve('hrs','A','a',sized,2,fixed,geometry=geometry))
    await started.wait()
    await r.admin.execute("UPDATE public.capital_allocation SET entries='[{\"strategy_id\":\"hrs\",\"allocated_amount\":240}]'")
    await tx.commit()
    await task
    assert r.store.reservation_audit['risk_decision'].budget_inputs['allocation']==D(240)
    assert r.store.reservation_audit['risk_decision'].quantity<initial.quantity


@pytest.mark.asyncio
@pytest.mark.parametrize('column',['original_quantity','original_pressure_risk'])
async def test_floor_final_authorization_rejects_tampered_original_intent(runtime,monkeypatch,column):
    from shared.entry_risk_policy import entry_allowed
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    await r.admin.execute(f'UPDATE trading.entry_risk_reservation SET {column}={column}+1 WHERE client_order_id=$1',client)
    assert not await entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value',[('entry_price','0.1'),('risk_stop_price','0.099'),('sl',456)])
async def test_floor_risk_fields_are_bound_to_immutable_equity_parent(runtime,field,value):
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():
        base=await original()
        local=base.slot_evidence['local']['WLDUSDT']
        if field=='sl':local['algo_ids']['sl']=value
        else:local[field]=value
        return base
    with pytest.raises(EntryDenied,match='parent'):
        await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    assert r.store.reservation_audit is None


@pytest.mark.asyncio
async def test_floor_parent_binding_normalizes_risk_numbers_and_ignores_unrelated_local_fields(runtime):
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():
        base=await original();local=base.slot_evidence['local']['WLDUSDT']
        local.update(entry_price=D('10.0000'),risk_stop_price=D('9.90000'),peak_price=123)
        local['algo_ids']['sl']='123'
        return await attach_financial_receipt(r,base)
    assert await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)


@pytest.mark.asyncio
async def test_floor_final_authorization_checks_raw_parent_after_self_consistent_geometry_tamper(runtime,monkeypatch):
    import shared.entry_risk_policy as p
    from strategies.hrs.risk_budget import assess_budget_inputs
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    saved=json.loads(await r.admin.fetchval('SELECT geometry FROM trading.entry_risk_reservation WHERE client_order_id=$1',client))
    context=saved['hrs_budget_context']
    context['local_positions']['WLDUSDT'].update(entry_price='0.1',risk_stop_price='0.099')
    from strategies.hrs.risk_budget import calculate_open_position_risk
    value=calculate_open_position_risk(context['local_positions'],fee_rate=D('.0005'),pressure_slippage=D('.02'))
    for key in ('local_risk_by_symbol','open_risk_by_symbol'):context[key]['WLDUSDT']=str(value)
    context['existing_open_risk']=str(value)
    inputs=dict(saved['hrs_budget_inputs'],existing_open_risk=str(value))
    forged=assess_budget_inputs(inputs)
    forged=replace(forged,policy_revision=2,effective_allocation=D(1000),client_order_id=client)
    saved['hrs_budget_inputs']=p._hrs_budget_json(forged.budget_inputs)
    saved['hrs_budget_decision']=p._hrs_budget_json(forged)
    await r.admin.execute('UPDATE trading.entry_risk_reservation SET geometry=$1::jsonb WHERE client_order_id=$2',json.dumps(saved),client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=forged,quantity=forged.quantity)


@pytest.mark.asyncio
async def test_floor_audit_records_exact_locked_policy_and_final_guard_checks_it(runtime,monkeypatch):
    import shared.entry_risk_policy as p
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    audit=r.store.reservation_audit
    actual=dict(await r.admin.fetchrow("SELECT * FROM trading.strategy_risk_policy WHERE revision=2"))
    assert audit['budget_context']['locked_policy']==p._hrs_budget_json(actual)
    decision=replace(audit['risk_decision'],client_order_id=client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    await r.admin.execute("UPDATE trading.entry_risk_reservation SET geometry=jsonb_set(geometry,'{hrs_budget_context,locked_policy,reason}','\"legacy\"'::jsonb) WHERE client_order_id=$1",client)
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize('tamper',['omit','understate','slot_symbols'])
async def test_floor_final_authorization_binds_pending_sources_to_actual_rows(runtime,monkeypatch,tamper):
    import shared.entry_risk_policy as p
    from strategies.hrs.risk_budget import assess_budget_inputs
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state,pressure_risk) VALUES('pending','test','hrs',2,'B',1,1,100,10,10,'reserved',28)")
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    saved=json.loads(await r.admin.fetchval('SELECT geometry FROM trading.entry_risk_reservation WHERE client_order_id=$1',client))
    context=saved['hrs_budget_context']
    if tamper=='omit':
        context['pending_reservations']=[];context['reservation_risk_by_symbol']={}
        context['open_risk_by_symbol']=dict(context['local_risk_by_symbol'])
        # Even a coherent alteration of both captured symbol lists cannot hide B.
        context['reservation_symbols']=[];saved['slot_context']['reservation_symbols']=[]
    elif tamper=='understate':
        context['pending_reservations'][0]['pressure_risk']='1'
        context['reservation_risk_by_symbol']={'B':'1'}
        context['open_risk_by_symbol']=dict(context['local_risk_by_symbol'],B='1')
    else:saved['slot_context']['reservation_symbols']=[]
    risk=sum(map(D,context['open_risk_by_symbol'].values()))
    context['existing_open_risk']=str(risk)
    forged=replace(assess_budget_inputs(dict(saved['hrs_budget_inputs'],existing_open_risk=str(risk))),policy_revision=2,effective_allocation=D(1000),client_order_id=client)
    saved['hrs_budget_inputs']=p._hrs_budget_json(forged.budget_inputs)
    saved['hrs_budget_decision']=p._hrs_budget_json(forged)
    saved['quantity']=str(forged.quantity);saved['exit_ratios']=[str(x) for x in forged.exit_ratios]
    await r.admin.execute('UPDATE trading.entry_risk_reservation SET geometry=$1::jsonb,quantity=$2,original_quantity=$2,pressure_risk=$3,original_pressure_risk=$3,margin=$4 WHERE client_order_id=$5',json.dumps(saved),forged.quantity,forged.worst_loss,forged.quantity*10,client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=forged,quantity=forged.quantity)


@pytest.mark.asyncio
async def test_pending_binding_normalizes_amounts_and_allows_only_forward_submission_state(runtime):
    import copy
    from shared.entry_risk_policy import _bind_hrs_floor_pending_to_rows
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    await r.admin.execute("INSERT INTO trading.entry_risk_reservation(client_order_id,account_id,strategy_id,revision,symbol,quantity,original_quantity,price,leverage,margin,state,pressure_risk) VALUES('pending','test','hrs',2,'B',1,1,100,10,10,'reserved',28)")
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    context=r.store.reservation_audit['budget_context'];slot=r.store.reservation_audit['slot_context']
    rows=copy.deepcopy(context['pending_reservations'])
    rows[0].update(state='submitting',quantity=D('1.000'),pressure_risk=D('28.000'))
    _bind_hrs_floor_pending_to_rows(context,slot,rows,account='test',client_id=client)
    reversed_context=copy.deepcopy(context);reversed_context['pending_reservations'][0]['state']='submitting'
    rows[0]['state']='reserved'
    with pytest.raises(EntryDenied,match='sources changed'):
        _bind_hrs_floor_pending_to_rows(reversed_context,slot,rows,account='test',client_id=client)


@pytest.mark.asyncio
@pytest.mark.parametrize('tamper',['allocation','remaining_margin'])
async def test_final_budget_finance_is_bound_to_actual_allocation_and_parent_margin(runtime,monkeypatch,tamper):
    import shared.entry_risk_policy as p
    from strategies.hrs.risk_budget import assess_budget_inputs
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    actual_allocation=240 if tamper=='allocation' else 2000
    await r.admin.execute('UPDATE public.capital_allocation SET entries=$1::jsonb',json.dumps([dict(strategy_id='hrs',allocated_amount=actual_allocation)]))
    async def snapshot():return await original(margin=100 if tamper=='allocation' else 999)
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    initial=r.store.reservation_audit['risk_decision']
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    honest=replace(initial,client_order_id=client)
    assert await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=honest,quantity=honest.quantity)
    saved=json.loads(await r.admin.fetchval('SELECT geometry FROM trading.entry_risk_reservation WHERE client_order_id=$1',client))
    inputs=dict(saved['hrs_budget_inputs'])
    if tamper=='allocation':
        saved['hrs_budget_context']['full_allocation']='1000';inputs['allocation']='1000'
    else:
        saved['hrs_budget_context']['remaining_margin']='32';inputs['remaining_margin']='32'
    forged=replace(assess_budget_inputs(inputs),policy_revision=2,effective_allocation=D(1000),client_order_id=client)
    assert forged.quantity>initial.quantity
    saved['hrs_budget_inputs']=p._hrs_budget_json(forged.budget_inputs);saved['hrs_budget_decision']=p._hrs_budget_json(forged)
    saved['quantity']=str(forged.quantity);saved['exit_ratios']=[str(x) for x in forged.exit_ratios]
    await r.admin.execute('UPDATE trading.entry_risk_reservation SET geometry=$1::jsonb,quantity=$2,original_quantity=$2,pressure_risk=$3,original_pressure_risk=$3,margin=$4 WHERE client_order_id=$5',json.dumps(saved),forged.quantity,forged.worst_loss,forged.quantity*10,client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=forged,quantity=forged.quantity)


@pytest.mark.asyncio
async def test_floor_margin_cap_uses_actual_monthly_multiplier(runtime):
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():return await original(margin=490)
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    assert await r.admin.fetchval('SELECT margin FROM trading.entry_risk_reservation WHERE client_order_id=$1',client)<=D(10)


@pytest.mark.asyncio
async def test_floor_margin_snapshot_must_equal_actual_receipt_inventory(runtime):
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():return replace(await original(),account_margin=D(101))
    with pytest.raises(EntryDenied):await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)


@pytest.mark.asyncio
async def test_final_finance_refuses_parent_superseded_by_current_equity_observation(runtime,monkeypatch):
    from shared.entry_risk_policy import entry_allowed
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    foreign=next(row for row in r.inventory if row['symbol']=='BNBUSDT')
    foreign['markPrice']=str(D(foreign['markPrice'])+250)
    encoded,digest=canonical(r.payload)
    await r.admin.execute('INSERT INTO trading.hrs_equity_evidence VALUES($1,$2,$3,$4,$4,$5::jsonb) ON CONFLICT DO NOTHING','test',digest,'seg',r.at,encoded)
    await r.admin.execute('UPDATE trading.strategy_equity_gate SET evidence_sha256=$1',digest)
    assert not await entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
@pytest.mark.parametrize('tamper',['missing','hash','run','event','available','account','symbol','signal','equity','allocation','inventory','independent'])
async def test_floor_receipt_sources_cannot_be_substituted_or_finances_tampered(runtime,tamper):
    import copy
    r=runtime;original=await enable(r);sized,geometry=proposal(plan())
    async def snapshot():
        base=await original()
        if tamper=='missing':return replace(base,financial_receipt=None)
        if tamper in ('hash','run','event','available'):
            receipt=dict(base.financial_receipt)
            key=dict(hash='payload_sha256',run='run_id',event='event_time',available='available_at')[tamper]
            receipt[key]='f'*64 if tamper=='hash' else 'wrong' if tamper=='run' else r.at.isoformat()
            return replace(base,financial_receipt=receipt)
        if tamper=='equity':return replace(base,equity=D(20000))
        if tamper=='allocation':return replace(base,allocation=D(2000))
        if tamper=='account':return await attach_financial_receipt(r,base,account_id='other-account')
        if tamper=='symbol':return await attach_financial_receipt(r,base,symbol='B')
        if tamper=='signal':return await attach_financial_receipt(r,base,signal_id='different-intent')
        changed=copy.deepcopy(base.slot_evidence)
        changed['inventory' if tamper=='inventory' else 'independent'][0]['positionAmt']='29'
        return await attach_financial_receipt(r,replace(base,slot_evidence=changed))
    with pytest.raises(EntryDenied):
        await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    assert r.store.reservation_audit is None
    assert await r.admin.fetchval('SELECT count(*) FROM trading.entry_risk_reservation')==0


@pytest.mark.asyncio
@pytest.mark.parametrize('field',['snapshot_account_equity','snapshot_effective_allocation','account_margin'])
async def test_final_finance_compares_geometry_to_actual_independent_receipt(runtime,monkeypatch,field):
    import shared.entry_risk_policy as p
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    client=await r.store.reserve('hrs','A','a',sized,2,snapshot,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    await r.admin.execute('UPDATE trading.entry_risk_reservation SET geometry=jsonb_set(geometry,$1::text[],to_jsonb(99999::text)) WHERE client_order_id=$2',['hrs_budget_context',field],client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)


@pytest.mark.asyncio
async def test_floor_uses_existing_read_only_decision_receipt_permission(runtime):
    import asyncpg
    r=runtime;snapshot=await enable(r)
    await snapshot()
    async with r.pool.acquire() as conn:
        assert await conn.fetchval('SELECT count(*) FROM hrs.hrs_decision_evidence')==1
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("INSERT INTO hrs.hrs_decision_evidence SELECT * FROM hrs.hrs_decision_evidence LIMIT 1")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("UPDATE hrs.hrs_decision_evidence SET payload='{}'")


@pytest.mark.asyncio
@pytest.mark.parametrize('tamper',['other_intent','context_receipt'])
async def test_final_receipt_identity_remains_bound_to_durable_intent(runtime,monkeypatch,tamper):
    import shared.entry_risk_policy as p
    r=runtime;snapshot=await enable(r);sized,geometry=proposal(plan())
    base=await snapshot()
    async def fixed():return base
    client=await r.store.reserve('hrs','A','a',sized,2,fixed,geometry=geometry)
    decision=replace(r.store.reservation_audit['risk_decision'],client_order_id=client)
    saved=json.loads(await r.admin.fetchval('SELECT geometry FROM trading.entry_risk_reservation WHERE client_order_id=$1',client))
    if tamper=='other_intent':
        other=await attach_financial_receipt(r,base,signal_id='other-intent')
        saved['hrs_financial_receipt']=other.financial_receipt
        saved['hrs_budget_context']['financial_receipt']=other.financial_receipt
        saved['signal_id']=saved['hrs_budget_context']['signal_id']='other-intent'
    else:saved['hrs_budget_context']['financial_receipt']['run_id']='forged-context-run'
    await r.admin.execute('UPDATE trading.entry_risk_reservation SET geometry=$1::jsonb WHERE client_order_id=$2',json.dumps(saved),client)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','test')
    assert not await p.entry_allowed(SimpleNamespace(db=SimpleNamespace(pool=r.pool)),'hrs',risk_decision=decision,quantity=decision.quantity)
