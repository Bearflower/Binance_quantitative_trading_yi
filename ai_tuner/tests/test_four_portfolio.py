from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from shared import live_portfolio as live
from scripts.ops import four_strategy as ops
from shared.entry_risk_policy import EntryDenied, RiskPolicyStore, activate_policies
from shared.capital_manager import CapitalManager

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def four(monkeypatch):
    monkeypatch.setenv(live.VARIABLE, live.PROFILE)


def ledger():
    return [dict(strategy_id=s, allocated_amount=v) for s, v in zip(
        (*live.MAIN, 'hrs'), ('74.88930191', '112.34110424', '93.61162738', '52.36'))]


def test_config_keeps_historical_source_and_grid_isolated(monkeypatch):
    src = yaml.safe_load((ROOT/'ai_tuner/config.yaml').read_text())
    out = live.runtime_config(src)
    assert {s['strategy_id'] for s in out['strategies']} == set(live.LIVE)
    assert 'hrs' in src['capital_allocation']['participating_strategies']
    assert out['capital_allocation']['participating_strategies'] == list(live.MAIN)
    assert not out['capital_allocation']['fallback']
    assert 'hrs' not in out['purpose_driven_mvp']['candidates']
    assert 'snapshot_collection' not in out
    monkeypatch.setenv(live.VARIABLE, 'typo')
    with pytest.raises(ValueError):
        live.runtime_config(src)
    monkeypatch.delenv(live.VARIABLE)
    assert live.runtime_config(src) is src


def test_compose_no_resurrection():
    source = yaml.safe_load((ROOT/'docker-compose.yml').read_text())
    services = ops.candidate(source)['services']
    assert set(source['services'])-set(services) == set(ops.RETIRED_SERVICES)
    for name in ops.REQUIRED:
        assert 'TRADING_PORTFOLIO=four-v1' in services[name]['environment']
    # 网格处于非交易留守状态，候选清单不得误启用执行器。
    assert services['grid-executor']['profiles'] == ['maintenance-disabled-97']
    assert services['ai-tuner']['logging'] == {'driver':'journald'}
    assert './strategies/hrs:/app/strategies/hrs:ro' in services['ai-tuner']['volumes']
    assert not any('consumer_receipts/hrs' in v for v in services['ai-tuner']['volumes'])
    source['services']['grid-executor']['depends_on'] = ['hrs-strategy']
    with pytest.raises(ValueError):
        ops.candidate(source)


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1', '0.123456789'])
def test_frozen_ledger_never_rebalances(value):
    rows = ledger()
    result = live.frozen_summary(rows)
    assert result['main_total_usdt']=='280.84203353'
    assert result['ledger_total_usdt']=='333.20203353'
    assert result['frozen_hrs_usdt']=='52.36'
    assert set(result['main_allocations']) == set(live.MAIN)
    rows[-1]['allocated_amount']=value
    with pytest.raises(ValueError):
        live.frozen_summary(rows)
    with pytest.raises(ValueError):
        live.frozen_summary(rows[:3]+rows[:1])


@pytest.mark.asyncio
async def test_no_entry_or_policy_or_capital_fallback():
    store = RiskPolicyStore(SimpleNamespace(pool=object()))
    snapshot = AsyncMock()
    for coro in (store.policy('hrs'), store.reserve('hrs','X','id',None,1,snapshot),
                 activate_policies(None,[dict(strategy_id='hrs',mode='reduced')],
                                   expected_revision=1,valid_hours=24)):
        with pytest.raises(EntryDenied,match='retired'):
            await coro
    with pytest.raises(EntryDenied,match='retired'):
        async with store.submitting('hrs','id'):
            pytest.fail('retired submission entered')
    snapshot.assert_not_awaited()
    cap = CapitalManager.__new__(CapitalManager)
    cap.strategy_id = 'hrs'
    assert not cap.can_open_position(0,1)
    assert (await cap.can_open_within_limit(0,1))[0] is False


@pytest.mark.asyncio
async def test_legacy_writes_blocked_and_shadow_only_reads_current_ledger(tmp_path):
    from ai_tuner.allocation.classic_publication import publish_classic_allocation
    from ai_tuner.allocation.daily_refresher import DailyAllocationRefresher
    from ai_tuner.allocation.config_updater import AllocationConfigUpdater
    from ai_tuner.monitor.evidence_jobs import EvidenceJobs
    with pytest.raises(ValueError, match='approval_required'):
        await publish_classic_allocation(None,None,None,None,None,None)
    assert not await AllocationConfigUpdater().update_all(None,{},None,None,None)
    assert await DailyAllocationRefresher({},None).run_daily_refresh() is None
    db = SimpleNamespace(fetch_all=AsyncMock(return_value=[dict(id=23,entries=ledger())]))
    cfg = live.runtime_config(yaml.safe_load((ROOT/'ai_tuner/config.yaml').read_text()))
    jobs = EvidenceJobs(db,None,None,None,cfg,tmp_path)
    result = await jobs.run_allocation_shadow()
    assert result['ledger_id']==23 and result['allocation'] is None
    assert result['live_activation_eligible'] is False
    db.fetch_all.return_value = []
    assert 'ledger_unverified' in (await jobs.run_allocation_shadow())['activation_blocks']


def test_missing_proof_cannot_clear_exit():
    db = dict(positions=0,claims=0,reservations=0,entry_permissions=0)
    checks = dict.fromkeys(ops.EXIT_PROOFS, True)
    assert ops.exit_blockers(db,checks) == []
    for k in checks:
        assert ops.exit_blockers(db,{**checks,k:1}) == [k]
    for k in db:
        assert ops.exit_blockers({**db,k:False},checks) == [k]


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint,args,status', [
    ('_handle_approval', dict(strategy_id='hrs',action='confirm'),404),
    ('_handle_approval', dict(strategy_id='hrs',action='reject'),404),
    ('_handle_trigger', dict(strategy_ids=['hrs'],force=True),400),
    ('_handle_rollback', dict(strategy_id='hrs',backup_file='any'),404),
])
async def test_retired_admin_requests_stop_before_access(endpoint,args,status):
    from ai_tuner.main import StratTuneAI
    app = StratTuneAI()
    app.config = app.load_config()
    app.db_handler = AsyncMock()
    app.weekly_job = AsyncMock()
    response = await getattr(app,endpoint)(SimpleNamespace(json=AsyncMock(return_value=args)))
    assert response.status == status
    assert not app.db_handler.mock_calls and not app.weekly_job.mock_calls


@pytest.mark.asyncio
async def test_retired_history_does_not_suppress_catchup():
    from ai_tuner.main import StratTuneAI
    app = StratTuneAI()
    app.config = app.load_config()
    app.db_manager = SimpleNamespace(fetch_one=AsyncMock(return_value=None))
    app.weekly_job = AsyncMock()
    await app._check_catch_up()
    query, ids = app.db_manager.fetch_one.await_args.args
    assert 'strategy_id = ANY' in query and ids == list(live.LIVE)


def test_pinned_exit_readings_cannot_be_replayed_or_rescoped():
    import json, hashlib
    db = dict(positions=0,claims=0,reservations=0,entry_permissions=0)
    def signed(at):
        return dict(dict.fromkeys(ops.EXIT_PROOFS, True), account='default', strategy='hrs',
                    uid_sha256='a'*64, source='signed-exchange-and-local-v1', observed_ms=at)
    def pins(readings):
        return [hashlib.sha256(json.dumps(r,sort_keys=True,separators=(',',':')).encode()).hexdigest()
                for r in readings]
    rows = [signed(900000),signed(940000)]
    args = dict(now_ms=1000000,approved_uid='a'*64,expected_hashes=pins(rows))
    assert ops.observed_blockers(db,rows,**args)==[]
    for k,v in [('approved_uid','b'*64),('now_ms',1020001),('now_ms',939999)]:
        assert ops.observed_blockers(db,rows,**{**args,k:v})
    assert ops.observed_blockers(db,[rows[0]]*2,**{**args,'expected_hashes':pins([rows[0]]*2)})
    rows[0]['conditional_orders_clear']=False
    assert ops.observed_blockers(db,rows,**args)==['invalid_exit_evidence']
    assert ops.observed_blockers(db,rows,**{**args,'expected_hashes':pins(rows)})==['conditional_orders_clear']


def test_january_preview_conserves_ledger():
    rows = ledger()
    result = live.january_preview('2026-12', rows)
    assert result['active'] is False and result['grid_account'] == 'separate'
    assert result['main_allocations'] == dict(btc_eth='88.85161303',
        btc_eth_aggressive='133.28590422', new_coin='111.06451628')
    assert result['total_usdt']=='333.20203353' and rows == ledger()
    assert live.january_preview('2026-12', list(reversed(rows))) == result
    for source, data in [('2027-01', rows), ('2026-12', rows[:-1]),
                         ('2026-12', rows+[rows[0]]),
                         ('2026-12', rows[:3]+[dict(rows[3], strategy_id='grid')]),
                         ('2026-12', rows[:3]+[dict(rows[3], allocated_amount='52.37')]),
                         ('2026-12', [dict(rows[0],allocated_amount='1')]+rows[1:])]:
        with pytest.raises(ValueError):
            live.january_preview(source, data)


@pytest.mark.asyncio
async def test_shadow_next_month_uses_text_month_and_never_writes(tmp_path):
    from datetime import datetime
    from ai_tuner.monitor.evidence_jobs import BEIJING, EvidenceJobs
    db = SimpleNamespace(fetch_all=AsyncMock(return_value=[dict(id=23,entries=ledger())]))
    cfg = live.runtime_config(yaml.safe_load((ROOT/'ai_tuner/config.yaml').read_text()))
    jobs = EvidenceJobs(db,None,None,None,cfg,tmp_path)
    preview = await jobs.run_allocation_shadow(now=datetime(2027,1,1,10,5,tzinfo=BEIJING))
    assert preview['january_preview']['active'] is False
    assert 'main_allocations' not in preview['january_preview']
    assert preview['approved_rule']['rank_weights']==[30,25,20]
    assert preview['approved_rule']['independent_risk_check_required']
    assert not preview['approved_rule']['automatic_entry_renewal']
    assert preview['allocation'] is None and not preview['live_activation_eligible']
    sql,month = db.fetch_all.call_args.args
    assert month=='2026-12' and '2027-01' in sql and 'NOT EXISTS' in sql
    db.fetch_all.return_value=[]
    failed = await jobs.run_allocation_shadow(now=datetime(2027,1,3,10,5,tzinfo=BEIJING))
    assert 'january_preview' not in failed and 'ledger_unverified' in failed['activation_blocks']
    db.fetch_all.return_value=[dict(id=23,entries=ledger())]
    later = await jobs.run_allocation_shadow(now=datetime(2027,1,4,10,5,tzinfo=BEIJING))
    assert 'january_preview' not in later and db.fetch_all.call_args.args[1]=='2027-01'
