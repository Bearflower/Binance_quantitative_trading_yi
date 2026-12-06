"""Scoped replay reuse must retain every source/owner/fill check and exact bounds."""
import copy
from datetime import timedelta

import pytest
from strategies.hrs.equity_evidence import EvidenceBlocked
from tests.test_strategies.test_hrs_history_gap import inputs,START,END


@pytest.fixture(autouse=True)
def account_config(monkeypatch):
    monkeypatch.delenv('BINANCE_CLASSIC_CUTOVER_MS',raising=False)
    monkeypatch.delenv('TRADE_ACCOUNT_ID',raising=False)


def source():
    fill=dict(account_id='default',symbol='A',trade_id=1,order_id=1,trade_time_utc=START+timedelta(seconds=1),side='BUY',qty='1',price='10')
    owner=dict(account_id='default',symbol='A',order_id=1,strategy='hrs')
    return [fill],[owner],[]


def test_prefix_reuse_builds_original_owner_map_once_and_defends_results(monkeypatch):
    import strategies.hrs.equity_evidence as m
    fills,orders,opening=source();calls=[];original=m.order_owners
    def counted(*args):calls.append(True);return original(*args)
    monkeypatch.setattr(m,'order_owners',counted)
    replay=m.OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    first=replay.positions(through=END)
    assert first=={('hrs','A'):(1,10)}
    first.clear()
    assert replay.positions(through=END)=={('hrs','A'):(1,10)}
    assert calls==[True]


@pytest.mark.parametrize('changed',['fills','orders','opening','account','after','cutover'])
def test_source_binding_rejects_inplace_mutation_and_different_history_inputs(changed,monkeypatch):
    from strategies.hrs.equity_evidence import OwnedFillReplay
    fills,orders,opening=source();replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    replay.positions(through=END)
    account='default';after=START
    if changed=='fills':fills[0]['qty']='2'
    elif changed=='orders':orders[0]['strategy']='grid'
    elif changed=='opening':opening.append(dict(strategy='hrs',symbol='B',quantity='1',entry_price='5'))
    elif changed=='account':account='other'
    elif changed=='after':after+=timedelta(seconds=1)
    else:monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1795000000000')
    with pytest.raises(EvidenceBlocked,match='inventory_replay_source_changed'):
        replay.assert_inputs(account,fills,orders,after=after,opening_inventory=opening)


@pytest.mark.parametrize('bad',['duplicate_fill','owner_conflict','account','qty'])
def test_scoped_replay_keeps_original_strict_validation(bad):
    from strategies.hrs.equity_evidence import OwnedFillReplay,owned_fill_positions
    fills,orders,opening=source()
    if bad=='duplicate_fill':fills.append(dict(fills[0],qty='2'))
    elif bad=='owner_conflict':orders.append(dict(orders[0],strategy='grid'))
    elif bad=='account':fills[0]['account_id']='other'
    else:fills[0]['qty']='NaN'
    with pytest.raises(EvidenceBlocked) as expected:
        owned_fill_positions('default',fills,orders,through=END,after=START,opening_inventory=opening)
    replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    with pytest.raises(EvidenceBlocked,match=str(expected.value)):
        replay.positions(through=END)


@pytest.mark.parametrize('kind',['automatic_event_mark_gap_v2','accepted_live_mark_gap_v1'])
def test_gap_bounds_are_identical_with_replay_and_owner_map_is_shared(kind,monkeypatch):
    import strategies.hrs.equity_evidence as m
    from strategies.hrs.equity_history_gap import revalue_gap_bounds
    from strategies.hrs.accepted_live_gap import plan_live_gap
    manifest,state,points,opening,_=inputs();fills=[];orders=[]
    item=manifest['gaps'][0]
    if kind=='accepted_live_mark_gap_v1':item=dict(plan_live_gap('default',state,*points,fills,orders,opening),bars=item['bars'])
    receipt=dict(kind=kind,account_id='default',mark_gaps=[item])
    expected=revalue_gap_bounds(receipt,state,points,fills,orders,opening)
    calls=[];original=m.order_owners
    monkeypatch.setattr(m,'order_owners',lambda *args:(calls.append(True),original(*args))[1])
    replay=m.OwnedFillReplay('default',fills,orders,after=state.inception,opening_inventory=opening)
    assert revalue_gap_bounds(receipt,state,points,fills,orders,opening,replay=replay)==expected
    assert revalue_gap_bounds(receipt,state,points,fills,orders,opening,replay=replay)==expected
    assert calls==[True]


def test_new_invocation_uses_changed_source_and_never_reuses_prior_inventory():
    from strategies.hrs.equity_evidence import OwnedFillReplay
    fills,orders,opening=source();old=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    assert old.positions(through=END)[('hrs','A')][0]==1
    fills[0]['qty']='2'
    new=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    assert new.positions(through=END)[('hrs','A')][0]==2
    assert old.positions(through=END)[('hrs','A')][0]==1


def test_prefix_time_boundaries_and_identical_duplicates_match_strict_function():
    from strategies.hrs.equity_evidence import OwnedFillReplay,owned_fill_positions
    fills,orders,opening=source();fills.append(copy.deepcopy(fills[0]))
    at=fills[0]['trade_time_utc']
    for after in (START,at):
        replay=OwnedFillReplay('default',fills,orders,after=after,opening_inventory=opening)
        for through in (START,at,END,None):
            assert replay.positions(through=through)==owned_fill_positions('default',fills,orders,
                through=through,after=after,opening_inventory=opening)


@pytest.mark.asyncio
async def test_account_lock_timeout_retains_type_and_static_diagnostic_phase(monkeypatch):
    import asyncio
    import asyncpg
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock,Mock
    import strategies.hrs.equity_service as m
    error=asyncpg.LockNotAvailableError('private query information')
    queries=[]
    class Connection:
        async def execute(self,sql,*args):
            queries.append(sql)
            if sql=='SELECT pg_advisory_lock(hashtextextended($1,7183))':raise error
    @asynccontextmanager
    async def acquired():yield Connection()
    service=m.HrsEquityService.__new__(m.HrsEquityService)
    service.account='default';service.db=SimpleNamespace(pool=SimpleNamespace(acquire=acquired))
    with pytest.raises(asyncpg.LockNotAvailableError) as found:
        async with service._locked():pytest.fail('timed-out lock admitted')
    assert found.value is error
    assert error.hrs_equity_phase=='account_policy_session_lock'
    assert 'SELECT pg_advisory_unlock(hashtextextended($1,7183))' in queries
    service._refresh_lock=asyncio.Lock();service.db.fetch_one=AsyncMock(side_effect=error)
    service._deny=AsyncMock(return_value={'ready':False,'allowed':False})
    logger=Mock();monkeypatch.setattr(m,'log',logger)
    result=await service.refresh()
    assert result=={'ready':False,'allowed':False}
    fields=logger.warning.call_args.kwargs
    assert fields['reason']=='LockNotAvailableError' and fields['phase']=='account_policy_session_lock'
    assert 'private query information' not in str(fields)


@pytest.mark.parametrize('original,replacement',[
    ('decimal_one',True),('decimal_one',1),('decimal_one',1.0),
    ('int_one',True),('float_one','decimal_one'),
    ('binary_decimal',0.1),('decimal_one','decimal_quantum'),
])
def test_source_binding_preserves_numeric_types_and_decimal_representation(original,replacement):
    from decimal import Decimal
    from strategies.hrs.equity_evidence import OwnedFillReplay
    values={'decimal_one':Decimal(1),'int_one':1,'float_one':1.0,
            'binary_decimal':Decimal.from_float(.1),'decimal_quantum':Decimal('1.0')}
    fills,orders,opening=source();fills[0]['qty']=values[original]
    replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    replay.positions(through=END)
    fills[0]['qty']=values[replacement] if isinstance(replacement,str) else replacement
    with pytest.raises(EvidenceBlocked,match='inventory_replay_source_changed'):
        replay.assert_inputs('default',fills,orders,after=START,opening_inventory=opening)


@pytest.mark.parametrize('changed',['precision','rounding','trap','exponent','clamp','capitals'])
def test_cached_prefix_cannot_reuse_under_a_changed_decimal_context(changed):
    from decimal import localcontext,ROUND_DOWN,Inexact
    from strategies.hrs.equity_evidence import OwnedFillReplay
    fills,orders,opening=source();fills[0]['price']='1.23456789'
    with localcontext() as context:
        replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
        replay.positions(through=END)
        if changed=='precision':context.prec=3
        elif changed=='rounding':context.rounding=ROUND_DOWN
        elif changed=='trap':context.traps[Inexact]=not context.traps[Inexact]
        elif changed=='exponent':context.Emax-=1
        elif changed=='clamp':context.clamp=1-context.clamp
        else:context.capitals=1-context.capitals
        with pytest.raises(EvidenceBlocked,match='inventory_replay_decimal_context_changed'):
            replay.positions(through=END)


def test_decimal_sticky_flags_from_own_replay_do_not_invalidate_context():
    from decimal import localcontext,Inexact
    from strategies.hrs.equity_evidence import OwnedFillReplay
    fills,orders,opening=source()
    fills[0]['price']='1';fills.append(dict(fills[0],trade_id=2,qty='2',price='2'))
    with localcontext() as context:
        context.clear_flags()
        replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
        expected=replay.positions(through=END)
        assert context.flags[Inexact]
        assert replay.positions(through=END)==expected
        replay.assert_inputs('default',fills,orders,after=START,opening_inventory=opening)


def test_timestamp_binding_does_not_conflate_equal_instants_with_changed_source_timezone():
    from datetime import timezone
    from strategies.hrs.equity_evidence import OwnedFillReplay
    fills,orders,opening=source();replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
    fills[0]['trade_time_utc']=fills[0]['trade_time_utc'].astimezone(timezone(timedelta(hours=8)))
    with pytest.raises(EvidenceBlocked,match='inventory_replay_source_changed'):
        replay.assert_inputs('default',fills,orders,after=START,opening_inventory=opening)


@pytest.mark.parametrize('entry',['revalue_event','revalue_live','event_plan','constant_plan','gap_envelope','live_plan','live_envelope'])
def test_each_public_gap_entry_binds_full_source_once_before_private_pure_graph(entry,monkeypatch):
    from dataclasses import replace
    from strategies.hrs import equity_history_gap as gap,accepted_live_gap as live
    from strategies.hrs.equity_evidence import OwnedFillReplay
    manifest,state,points,opening,_=inputs();fills=[];orders=[]
    if entry=='constant_plan':state=replace(state,incomes=())
    context=OwnedFillReplay('default',fills,orders,after=state.inception,opening_inventory=opening)
    live_item=dict(live.plan_live_gap('default',state,*points,fills,orders,opening),bars=manifest['gaps'][0]['bars'])
    calls=[];original=gap._bound_replay
    def counted(replay,*args):
        if replay is not None:calls.append(True)
        return original(replay,*args)
    monkeypatch.setattr(gap,'_bound_replay',counted);monkeypatch.setattr(live,'_bound_replay',counted)
    if entry.startswith('revalue'):
        is_live=entry=='revalue_live'
        receipt=dict(kind=live.KIND if is_live else gap.EVENT_GAP_KIND,account_id='default',mark_gaps=[live_item if is_live else manifest['gaps'][0]])
        gap.revalue_gap_bounds(receipt,state,points,fills,orders,opening,replay=context)
    elif entry=='event_plan':gap.plan_event_gaps('default',state,points,fills,orders,opening,replay=context)
    elif entry=='constant_plan':gap.plan_constant_gaps('default',state,points,fills,orders,opening,replay=context)
    elif entry=='gap_envelope':gap.gap_nav_envelopes(dict(manifest,profile=gap.EVENT_GAP_KIND),state,points,fills,orders,opening,replay=context)
    elif entry=='live_plan':live.plan_live_gap('default',state,*points,fills,orders,opening,replay=context)
    else:live.live_gap_envelopes('default',state,live_item,fills,orders,opening,points[0].units,replay=context)
    assert calls==[True]


@pytest.mark.parametrize('entry',['revalue_event','revalue_live','event_plan','constant_plan','gap_envelope','live_plan','live_envelope'])
@pytest.mark.parametrize('damage',['numeric_type','decimal_context'])
def test_all_public_gap_boundaries_reject_changed_source_or_decimal_context(entry,damage):
    from dataclasses import replace
    from decimal import Decimal,localcontext
    from strategies.hrs import equity_history_gap as gap,accepted_live_gap as live
    from strategies.hrs.equity_evidence import OwnedFillReplay
    manifest,state,points,opening,_=inputs();fills=[];orders=[]
    if entry=='constant_plan':state=replace(state,incomes=())
    opening[0]['quantity']=Decimal(1)
    live_item=dict(live.plan_live_gap('default',state,*points,fills,orders,opening),bars=manifest['gaps'][0]['bars'])
    with localcontext() as arithmetic:
        context=OwnedFillReplay('default',fills,orders,after=state.inception,opening_inventory=opening)
        if damage=='numeric_type':opening[0]['quantity']=True
        else:arithmetic.prec-=1
        expected='inventory_replay_source_changed' if damage=='numeric_type' else 'inventory_replay_decimal_context_changed'
        with pytest.raises(EvidenceBlocked,match=expected):
            if entry.startswith('revalue'):
                is_live=entry=='revalue_live'
                receipt=dict(kind=live.KIND if is_live else gap.EVENT_GAP_KIND,account_id='default',mark_gaps=[live_item if is_live else manifest['gaps'][0]])
                gap.revalue_gap_bounds(receipt,state,points,fills,orders,opening,replay=context)
            elif entry=='event_plan':gap.plan_event_gaps('default',state,points,fills,orders,opening,replay=context)
            elif entry=='constant_plan':gap.plan_constant_gaps('default',state,points,fills,orders,opening,replay=context)
            elif entry=='gap_envelope':gap.gap_nav_envelopes(dict(manifest,profile=gap.EVENT_GAP_KIND),state,points,fills,orders,opening,replay=context)
            elif entry=='live_plan':live.plan_live_gap('default',state,*points,fills,orders,opening,replay=context)
            else:live.live_gap_envelopes('default',state,live_item,fills,orders,opening,points[0].units,replay=context)


def test_typed_binding_recurses_into_nested_metadata_and_dictionary_keys():
    from decimal import Decimal
    from strategies.hrs.equity_evidence import OwnedFillReplay
    for before,after in [({'proof':[Decimal(1)]},{'proof':[True]}),({1:'proof'},{True:'proof'})]:
        fills,orders,opening=source();orders[0]['metadata']=before
        replay=OwnedFillReplay('default',fills,orders,after=START,opening_inventory=opening)
        orders[0]['metadata']=after
        with pytest.raises(EvidenceBlocked,match='inventory_replay_source_changed'):
            replay.assert_inputs('default',fills,orders,after=START,opening_inventory=opening)


def test_prefix_cache_distinguishes_dst_fold_instants_like_fresh_strict_replay():
    from datetime import datetime,timezone
    from zoneinfo import ZoneInfo
    from strategies.hrs.equity_evidence import OwnedFillReplay,owned_fill_positions
    fills,orders,opening=source();fills[0]['trade_time_utc']=datetime(2026,11,1,5,45,tzinfo=timezone.utc)
    after=datetime(2026,10,31,tzinfo=timezone.utc)
    first=datetime(2026,11,1,1,30,tzinfo=ZoneInfo('America/New_York'),fold=0)
    second=first.replace(fold=1)
    assert first==second  # Python dictionary keys alias these distinct instants.
    replay=OwnedFillReplay('default',fills,orders,after=after,opening_inventory=opening)
    for through in (first,second):
        assert replay.positions(through=through)==owned_fill_positions('default',fills,orders,
            through=through,after=after,opening_inventory=opening)
