"""Integration boundaries: scheduled observations cannot become live allocations."""
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from shared.accounting.published_report import REPORT_VERSION
from ai_tuner.monitor import evidence_jobs as m
from ai_tuner.monitor.reduced_trial import BEIJING, assess_snapshot


def config():
    return {'account_risk': {'event_notifications_v2': True, 'budget': {'account_id':'default','budget_id':'budget','max_snapshot_age_ms':120000}},
            'capital_allocation': {'participating_strategies':['hrs'],'reserve_ratio':0.15,'rank_ratios':[0.85]}}


def job(tmp_path):
    return m.EvidenceJobs(None, None, None, SimpleNamespace(send_alert=AsyncMock(return_value=True)),config(),tmp_path)


@pytest.mark.asyncio
async def test_v1_notified_only_upgrade_requires_full_recovery_window(tmp_path, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(m.time, 'time', lambda: clock[0])
    obj = job(tmp_path)
    obj.config['account_risk']['event_notifications_v2'] = False
    signature = json.dumps(['BLOCKED_DATA', ['classic_risk_collection_failed:TimeoutError']])
    m.NotificationState(tmp_path/'account-risk-notified.json').mark_delivered(
        signature, datetime.fromtimestamp(clock[0]-3600, BEIJING))
    for minute in range(16):
        await obj._notify_risk(dict(status='VERIFIED', reasons=[], account_id='default', budget_id='budget',
                                   as_of_ms=int(clock[0]*1000)))
        assert obj.messenger.send_alert.await_count == (1 if minute == 15 else 0)
        clock[0] += 60


def test_latest_risk_rejects_other_budget_or_stale_evidence(tmp_path):
    obj=job(tmp_path)
    for stamp,budget in ((int(time.time()*1000)-180000,'budget'),(int(time.time()*1000),'other')):
        (tmp_path/'account-risk-latest.json').write_text(json.dumps(dict(account_id='default',budget_id=budget,as_of_ms=stamp,status='VERIFIED')))
        assert obj.latest_risk()['status']=='BLOCKED_DATA'


@pytest.mark.asyncio
async def test_breached_risk_blocks_activation_even_with_complete_profit_inputs(tmp_path,monkeypatch):
    obj=job(tmp_path)
    now=datetime(2026,11,17,tzinfo=BEIJING)
    risk=dict(account_id='default',budget_id='budget',status='SAFETY_REVIEW',current_equity_usd='100',max_drawdown_ratio='0.05')
    monkeypatch.setattr(obj,'latest_risk',lambda:risk)
    start=int(datetime(2026,10,1,tzinfo=BEIJING).timestamp()*1000)
    end=int(datetime(2026,11,1,tzinfo=BEIJING).timestamp()*1000)
    common=dict(account_id='default',start_ms=start,end_ms=end,coverage_complete=True,source_id='s')
    report=dict(account_id='default',start_ms=start,end_ms=end,requested_end_ms=end,
                window_key=f'monthly:{start}',publication_status='published',refresh_error=None,
                report_version=REPORT_VERSION+'-derived-v1',account_coverage_complete=True,
                strategy_attribution_complete=True,report_id='r',by_strategy={'hrs':{'net_usdt':'2'}})
    monkeypatch.setattr(m.history_process, 'monthly_inputs', AsyncMock(return_value=(
        report, {'hrs':dict(common,average_capital_usdt='20')}, {'hrs':dict(common,owned_entry_fills=3)})))
    result=await obj.run_allocation_shadow(now=now)
    assert result['status']=='PREVIEW'
    assert result['live_activation_eligible'] is False
    assert 'account_risk_unverified_or_budget_breached' in result['activation_blocks']
    assert result['allocation']['entries'][0]['allocated_amount']==85
    assert (tmp_path/'allocation-shadow-latest.json').exists()


@pytest.mark.asyncio
async def test_missing_risk_never_uses_configured_total_as_capital_pool(tmp_path,monkeypatch):
    obj=job(tmp_path)
    obj.config['capital_allocation']['total_capital']=1000
    monkeypatch.setattr(m.history_process, 'monthly_inputs', AsyncMock(return_value=({}, {}, {})))
    result=await obj.run_allocation_shadow(now=datetime(2026,11,17,tzinfo=BEIJING))
    assert result['status']=='BLOCKED_DATA'
    assert result['allocation'] is None
    assert 'capital_pool_unverified' in result['reasons']


@pytest.mark.asyncio
async def test_repeated_risk_failure_notifies_only_once_and_omits_raw_evidence(tmp_path,monkeypatch):
    obj=job(tmp_path)
    monkeypatch.setattr(m,'collect_account_risk',AsyncMock(return_value={
        'status':'BLOCKED_DATA','reasons':['cashflow_gap:1:2'],'evidence':{'secret_raw':'not_public'}}))
    await obj.sample_risk(); await obj.sample_risk()
    obj.messenger.send_alert.assert_awaited_once()
    assert 'evidence' not in json.loads((tmp_path/'account-risk-latest.json').read_text())


def test_scheduler_registers_independent_minute_collectors_and_daily_shadow(tmp_path):
    calls=[]
    m.register_evidence_jobs(SimpleNamespace(add_job=lambda *a,**kw:calls.append((a,kw))),job(tmp_path))
    assert {kwargs['id'] for _,kwargs in calls}=={'account_risk','entry_activity','pm_equity_valuation','new_coin_recovery','allocation_shadow'}
    assert all(kwargs['max_instances']==1 for _,kwargs in calls)


def test_stale_previously_confirmed_safety_review_never_becomes_ordinary_data_gap(tmp_path):
    body=dict(account_id='default',budget_id='budget',as_of_ms=int(time.time()*1000)-180000,
              status='SAFETY_REVIEW',max_drawdown_ratio='0.05',known_breach=None)
    (tmp_path/'account-risk-latest.json').write_text(json.dumps(body))
    risk=job(tmp_path).latest_risk()
    assert risk['status']=='SAFETY_REVIEW'
    assert risk['max_drawdown_ratio'] is None


@pytest.mark.asyncio
async def test_first_baseline_pin_is_kept_and_passed_on_restart(tmp_path,monkeypatch):
    obj=job(tmp_path)
    obj.budget['account_identity']='default-pm'
    first=dict(account_id='default',account_identity='default-pm',exchange_time_ms=100)
    collect=AsyncMock(side_effect=[dict(status='VERIFIED',baseline=first),
                                  dict(status='BLOCKED_DATA',baseline=None)])
    monkeypatch.setattr(m,'collect_account_risk',collect)
    await obj.sample_risk(); await obj.sample_risk()
    assert json.loads((tmp_path/'account-risk-baseline-pin.json').read_text())==first
    assert collect.await_args_list[1].args[-1]['expected_baseline_time_ms']==100


@pytest.mark.asyncio
async def test_deployed_shadow_mode_still_blocks_live_job_after_policy_unfreeze(monkeypatch):
    from ai_tuner.allocation.monthly_job import MonthlyAllocationJob
    import ai_tuner.allocation.monthly_job as monthly
    import yaml
    cfg=yaml.safe_load((__import__('pathlib').Path(__file__).parents[1]/'config.yaml').read_text())
    assert cfg['capital_allocation']['mode']=='shadow_only'
    assert cfg['capital_allocation']['enabled'] is False
    db=SimpleNamespace(execute=AsyncMock(),execute_ddl=AsyncMock(),fetch_one=AsyncMock())
    monkeypatch.setattr(monthly,'allocation_frozen',AsyncMock(return_value=False))
    obj=MonthlyAllocationJob(cfg,db,None,None,None,None)
    assert await obj.run_monthly_allocation() is None
    db.execute.assert_not_called(); db.execute_ddl.assert_not_called()


@pytest.mark.asyncio
async def test_valuation_observations_keep_valid_and_failed_evidence(tmp_path, monkeypatch):
    obj = job(tmp_path)
    obj.budget['account_identity'] = 'default-pm'
    capture = AsyncMock(side_effect=[
        dict(status='VERIFIED_POINT', index_time_ms=123, reconstructed_usd='500.00'),
        TimeoutError(),
    ])
    monkeypatch.setattr(m, 'observe_pm_equity', capture)
    await obj.sample_equity_valuation()
    await obj.sample_equity_valuation()

    samples = [json.loads(p.read_text()) for p in (tmp_path / 'pm-equity').rglob('*.json')]
    assert len(samples) == 2
    assert {sample['status'] for sample in samples} == {'BLOCKED_DATA', 'VERIFIED_POINT'}
    assert {sample['account_scope'] for sample in samples} == {'default'}
    assert {sample['account_identity'] for sample in samples} == {'default-pm'}
    assert all(sample['method'] == 'pm-usdt-equity-bridge-v1' for sample in samples)
    assert all(p.stat().st_mode & 0o777 == 0o600
               for p in (tmp_path / 'pm-equity').rglob('*.json'))
    obj.messenger.send_alert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'algo_status, recovered, reduce_only, expected',
    [('NEW', False, True, 'WAIT_TP1'),
     ('FINISHED', False, True, 'WAIT_RECOVERY'),
     ('FINISHED', True, True, 'RECOVERY_TAIL_VERIFIED'),
     ('FINISHED', True, False, 'BLOCKED_DATA')],
)
async def test_new_coin_progress_requires_recovered_state_and_signed_tp1(
        tmp_path, monkeypatch, algo_status, recovered, reduce_only, expected):
    obj = job(tmp_path)
    row = dict(symbol='ETNUSDT', position_id='ETNUSDT_320067',
               entry_order_id='320067', tp1_algo_id='4569', quantity='0.29',
               opened_at=datetime(2026,11,19,tzinfo=BEIJING), entry_price='338.52',
               recovered_position_id='ETNUSDT_320067' if recovered else None,
               recovery_tp1_evidence='verified_tail' if recovered else None)
    obj.db = SimpleNamespace(fetch_all=AsyncMock(return_value=[row]))
    monkeypatch.setattr(m,'verify_tp1_tail',AsyncMock(return_value=True))
    monkeypatch.setattr(m,'owned_recovery_reduction_algos',AsyncMock(return_value=(4572,)))
    position = [dict(symbol='ETNUSDT',positionAmt='-0.21',positionSide='BOTH')]
    obj.pm = SimpleNamespace(
        get_position=AsyncMock(return_value=position),
        get_um_account_positions=AsyncMock(return_value=position),
        get_algo_order=AsyncMock(return_value=dict(
            algoId=4569, symbol='ETNUSDT', algoStatus=algo_status,
            orderType='TAKE_PROFIT', side='BUY', positionSide='BOTH',
            reduceOnly=True, quantity='0.08',
            actualOrderId='777' if algo_status == 'FINISHED' else '')),
        get_order=AsyncMock(return_value=dict(
            orderId=777, symbol='ETNUSDT', side='BUY', status='FILLED',
            positionSide='BOTH', reduceOnly=reduce_only, executedQty='0.08')),
    )

    result = await obj.sample_new_coin_recovery()

    assert result['positions'][0]['status'] == expected
    if expected in ('WAIT_RECOVERY','RECOVERY_TAIL_VERIFIED'):
        assert result['positions'][0]['tail_signed_verified'] is True
        assert result['positions'][0]['additional_tp_algo_ids'] == [4572]
    assert json.loads((tmp_path/'new-coin-recovery-latest.json').read_text()) == result
    assert len(list((tmp_path/'new-coin-recovery').glob('*.json'))) == 1
    await obj.sample_new_coin_recovery()
    assert len(list((tmp_path/'new-coin-recovery').glob('*.json'))) == 1
    obj.messenger.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_classic_observations_do_not_overwrite_or_reuse_reviewed_pm_budget(tmp_path, monkeypatch):
    from shared.readonly_client import ReadOnlyBinanceClient
    from ai_tuner.monitor.account_risk import collect_account_risk

    classic = ReadOnlyBinanceClient('classic-key', 'classic-secret', use_unified_account=False)
    get = AsyncMock(side_effect=[
        {'canTrade': True, 'dualSidePosition': False, 'multiAssetsMargin': False},
        {'totalMarginBalance': '302.5', 'totalWalletBalance': '300',
         'totalUnrealizedProfit': '2.5', 'availableBalance': '291'}])
    monkeypatch.setattr(classic, '_request', get)
    pm_bridge = AsyncMock()
    monkeypatch.setattr(m, 'observe_pm_equity', pm_bridge)
    jobs = m.EvidenceJobs(None, classic, None, SimpleNamespace(send_alert=AsyncMock()), config(), tmp_path)
    pm_latest = tmp_path / 'account-risk-latest.json'
    old = json.dumps({'status': 'VERIFIED', 'account_id': 'default', 'budget_id': 'budget',
                      'as_of_ms': int(time.time()*1000)})
    pm_latest.write_text(old)
    assert jobs.latest_risk()['status'] == 'BLOCKED_DATA'
    report = await jobs.sample_risk()
    assert report['budget_id'] is None and report['current_drawdown_ratio'] is None
    assert report['account_mode'] == 'classic' and report['current_equity_usd'] is None
    assert (tmp_path / 'classic' / 'account-risk-latest.json').is_file()
    assert pm_latest.read_text() == old
    assert (await collect_account_risk(None, classic, None, config()['account_risk']['budget']))['status'] == 'BLOCKED_DATA'
    get.assert_not_awaited()
    point = await jobs.sample_equity_valuation()
    assert point['margin_balance_usdt'] == '302.5' and point['status'] == 'VERIFIED_POINT'
    assert point['method'] == 'classic-usdt-margin-balance-v1'
    assert not (tmp_path / 'pm-equity').exists()
    assert [call.args[1] for call in get.await_args_list] == ['/fapi/v1/accountConfig', '/fapi/v3/account']
    pm_bridge.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize('approved,ready', [(True, True), (True, False), (False, False)])
async def test_classic_shadow_reports_live_approval_separately(tmp_path, monkeypatch, approved, ready):
    obj = job(tmp_path)
    obj.classic = True
    policy = SimpleNamespace(automatic_allocation=True, revision=1, receipt_sha256='receipt') if approved else None
    # A cached approval must not survive revocation in the database.
    obj._classic_policy = SimpleNamespace(automatic_allocation=True)
    monkeypatch.setattr(m, 'read_history_acceptance', AsyncMock(return_value=policy))
    monkeypatch.setattr(obj, 'latest_risk', lambda: {'status': m.READY if ready else 'BLOCKED_DATA'})
    monkeypatch.setattr(m, 'risk_allows_allocation', lambda risk, actual, now: actual is policy and approved and ready)
    monkeypatch.setattr(m.history_process, 'monthly_inputs', AsyncMock(return_value=({}, {}, {})))
    result = await obj.run_allocation_shadow()
    assert obj._classic_policy is policy
    assert result['classic_live_allocation']['approved'] is approved
    assert result['classic_live_allocation']['risk_ready'] is ready
    assert result['live_activation_eligible'] is False  # research promotion remains separate
    message = obj.messenger.send_alert.await_args.args[1]
    if approved:
        assert '实盘分配保持冻结' not in message
        assert '经典账户自动分配已获审批' in message
        assert '研究晋级待办' in message
    else:
        assert '实盘分配保持冻结' in message


@pytest.mark.asyncio
async def test_risk_alert_exposes_attribution_reason_and_symbol(tmp_path, monkeypatch):
    clock=[time.time()]
    monkeypatch.setattr(m.time, 'time', lambda: clock[0])
    obj = job(tmp_path)
    risk = dict(status='BLOCKED_DATA', reasons=['current_income_attribution_pending'],
                income_attribution=dict(reason='post_cutoff_fill', symbol='XRPUSDT',
                                        pending=['post_cutoff_fill']))
    monkeypatch.setattr(m, 'collect_account_risk', AsyncMock(return_value=risk))
    for _ in range(3):
        await obj.sample_risk()
        clock[0]+=60
    message = obj.messenger.send_alert.await_args.args[1]
    assert 'post_cutoff_fill' in message and 'XRPUSDT' in message
    assert '新成交' in message and '下次采样' in message


@pytest.mark.asyncio
@pytest.mark.parametrize('ready', ['VERIFIED', m.READY])
async def test_risk_recovery_is_delivered_once_and_failed_delivery_is_retried(tmp_path, monkeypatch, ready):
    clock=[time.time()]
    monkeypatch.setattr(m.time, 'time', lambda: clock[0])
    obj = job(tmp_path)
    collect = AsyncMock(return_value=dict(status=ready, reasons=[]))
    monkeypatch.setattr(m, 'collect_account_risk', collect)
    if ready == m.READY:
        obj.classic = True
        obj._classic_policy = SimpleNamespace(account_id='default', revision=2, receipt_sha256='a'*64)
        monkeypatch.setattr(obj, '_capture_classic_risk', collect)
    await obj.sample_risk()
    obj.messenger.send_alert.assert_not_awaited()  # no initial recovery without an alert
    collect.return_value = dict(status='BLOCKED_DATA', reasons=['current_income_attribution_pending'])
    await obj.sample_risk()
    obj.messenger.send_alert.side_effect = [False, True, True]
    for _ in range(4):
        clock[0]+=60
        stamp = int(clock[0]*1000)
        collect.return_value = dict(status=ready, reasons=[], max_drawdown_ratio='0.0094', limit_ratio='0.05',
                                    account_id='default', as_of_ms=stamp, budget_id='budget')
        if obj.classic:
            collect.return_value.update(account_mode='classic', policy_revision=2, acceptance_sha256='a'*64,
                budget_id='default-classic-2', financial_evidence_verified=True,
                income_attribution=dict(ready=True, account_id='default', receipt_sha256='a'*64, coverage_end_ms=stamp))
        await obj.sample_risk()
    assert obj.messenger.send_alert.await_count == 3  # error, failed recovery, delivered recovery
    assert '恢复' in obj.messenger.send_alert.await_args.args[0]
    assert '不改变' in obj.messenger.send_alert.await_args.args[1]  # no implied allocation activation


@pytest.mark.asyncio
async def test_transient_reason_changes_share_one_continuous_incident(tmp_path, monkeypatch):
    clock=[time.time()]
    monkeypatch.setattr(m.time, 'time', lambda: clock[0])
    obj = job(tmp_path)
    collect = AsyncMock()
    monkeypatch.setattr(m, 'collect_account_risk', collect)
    for reason in ['post_cutoff_fill', 'post_cutoff_fill', 'classic_native_watermark_stale', 'post_cutoff_fill']:
        collect.return_value = dict(status='BLOCKED_DATA', reasons=['current_income_attribution_pending'],
                                   income_attribution=dict(reason=reason, symbol='XRPUSDT', pending=[reason]))
        await obj.sample_risk()
        clock[0]+=60
    assert obj.messenger.send_alert.await_count == 1


@pytest.mark.asyncio
async def test_structured_attribution_rejection_exposes_only_reason_and_symbol(tmp_path, monkeypatch):
    obj = job(tmp_path)
    monkeypatch.setattr(m, 'collect_account_risk', AsyncMock(return_value=dict(
        status='BLOCKED_DATA', reasons=['current_income_attribution_pending'],
        income_attribution=dict(pending=[dict(reason='unknown_order_owner', symbol='ETHUSDT',
                                             evidence={'secret': 'private-proof'})]))))
    await obj.sample_risk()
    message = obj.messenger.send_alert.await_args.args[1]
    assert 'unknown_order_owner' in message and 'ETHUSDT' in message
    assert 'private-proof' not in message


@pytest.mark.asyncio
async def test_transient_risk_does_not_flood_but_remains_blocked_across_restart(tmp_path, monkeypatch):
    clock=[time.time()]
    monkeypatch.setattr(m.time,'time',lambda:clock[0])
    gap=dict(status='BLOCKED_DATA',reasons=['current_income_attribution_pending'],
             income_attribution=dict(reason='classic_native_watermark_stale',pending=['classic_native_watermark_stale']))
    collect=AsyncMock(return_value=gap)
    monkeypatch.setattr(m,'collect_account_risk',collect)
    obj=job(tmp_path)
    assert (await obj.sample_risk())['status']=='BLOCKED_DATA'
    obj.messenger.send_alert.assert_not_awaited()
    clock[0]+=60
    assert (await obj.sample_risk())['status']=='BLOCKED_DATA'
    obj.messenger.send_alert.assert_not_awaited()
    assert len(list((tmp_path/'risk-health').rglob('*.json')))==2
    obj=job(tmp_path)  # threshold must survive restart
    clock[0]+=60
    await obj.sample_risk()
    obj.messenger.send_alert.assert_awaited_once()
    for minute in range(16):
        clock[0] += 60
        collect.return_value=dict(status='VERIFIED',reasons=[], account_id='default', budget_id='budget',
                                  as_of_ms=int(clock[0]*1000))
        await obj.sample_risk()
        if minute < 15:
            assert obj.messenger.send_alert.await_count == 1
    assert obj.messenger.send_alert.await_count==2
    assert '证据已持续满足恢复条件' in obj.messenger.send_alert.await_args.args[1]


@pytest.mark.asyncio
async def test_classic_collection_exception_keeps_safe_api_code_without_raw_error(tmp_path,monkeypatch):
    from shared.binance_api import BinanceAPIError
    from shared.accounting import classic_attribution
    obj=job(tmp_path);obj.classic=True
    monkeypatch.setattr(m,'read_history_acceptance',AsyncMock(return_value=SimpleNamespace(receipt_sha256='receipt',revision=2)))
    monkeypatch.setattr(classic_attribution,'reconcile_classic_attribution',AsyncMock(side_effect=BinanceAPIError(-1003,'secret-request')))
    result=await obj.sample_risk()
    assert result['collection_error_code']==-1003
    assert 'secret-request' not in json.dumps(result)
    obj.messenger.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_upgrade_keeps_legacy_delivered_alert_until_stable_recovery(tmp_path,monkeypatch):
    clock=[time.time()]
    monkeypatch.setattr(m.time,'time',lambda:clock[0])
    m.NotificationState(tmp_path/'account-risk-notified.json').mark_delivered(
        json.dumps(['BLOCKED_DATA',['current_income_attribution_pending']]),
        datetime.fromtimestamp(clock[0]-3600, BEIJING))
    monkeypatch.setattr(m, 'collect_account_risk', AsyncMock(side_effect=lambda *_: dict(
        status='VERIFIED', reasons=[], account_id='default', budget_id='budget', as_of_ms=int(clock[0]*1000))))
    obj=job(tmp_path)
    for minute in range(17):
        await obj.sample_risk()
        assert obj.messenger.send_alert.await_count == (0 if minute < 15 else 1)
        clock[0] += 60


@pytest.mark.asyncio
async def test_classic_sample_deadline_cancels_work_and_persists_block_without_immediate_notice(tmp_path,monkeypatch):
    import asyncio
    import shared.accounting.classic_attribution as attribution_module
    obj=job(tmp_path); obj.classic=True
    obj._classic_policy=SimpleNamespace(receipt_sha256='a'*64)
    monkeypatch.setattr(m,'CLASSIC_SAMPLE_TIMEOUT_SECONDS',.01,raising=False)
    monkeypatch.setattr(m,'read_history_acceptance',AsyncMock(return_value=obj._classic_policy))
    cancelled=[]
    async def waiting(*a,**kw):
        try: await asyncio.sleep(.1)
        finally: cancelled.append(True)
    monkeypatch.setattr(attribution_module,'reconcile_classic_attribution',waiting)
    collect=AsyncMock(return_value=dict(status='VERIFIED',reasons=[]))
    monkeypatch.setattr(m,'collect_classic_risk',collect)
    result=await obj.sample_risk()
    assert result['status']=='BLOCKED_DATA'
    assert result['reasons']==['classic_risk_collection_failed:TimeoutError']
    assert cancelled==[True]
    assert result['collection_stage']=='attribution'
    collect.assert_not_awaited()
    obj.messenger.send_alert.assert_not_awaited()
    assert json.loads((tmp_path/'account-risk-latest.json').read_text())['status']=='BLOCKED_DATA'


@pytest.mark.asyncio
async def test_deadline_in_native_capture_preserves_known_breach(tmp_path,monkeypatch):
    import asyncio
    import shared.accounting.classic_attribution as attribution_module
    obj=job(tmp_path);obj.classic=True;obj._classic_policy=SimpleNamespace(receipt_sha256='a'*64)
    monkeypatch.setattr(obj,'latest_risk',lambda:dict(known_breach={'id':'breach'},max_drawdown_ratio='0.06'))
    monkeypatch.setattr(m,'CLASSIC_SAMPLE_TIMEOUT_SECONDS',.01)
    monkeypatch.setattr(m,'read_history_acceptance',AsyncMock(return_value=obj._classic_policy))
    monkeypatch.setattr(attribution_module,'reconcile_classic_attribution',AsyncMock(return_value={'ready':True}))
    cancelled=[]
    async def waiting(*a,**kw):
        try: await asyncio.sleep(1)
        finally: cancelled.append(True)
    monkeypatch.setattr(m,'collect_classic_risk',waiting)
    result=await obj.sample_risk()
    assert result['status']=='SAFETY_REVIEW' and result['known_breach']=={'id':'breach'}
    assert result['max_drawdown_ratio']=='0.06' and cancelled==[True]
    assert result['collection_stage']=='native'
    obj.messenger.send_alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_gap_and_stale_watermark_do_not_alternate_notifications(tmp_path,monkeypatch):
    from copy import deepcopy
    clock=[time.time()];monkeypatch.setattr(m.time,'time',lambda:clock[0])
    base=dict(status='BLOCKED_DATA',reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1796362630769)
    mixed=dict(base,reasons=['classic_sampling_gap','current_income_attribution_pending'],
               income_attribution=dict(reason='classic_native_watermark_stale',pending=['classic_native_watermark_stale']))
    collect=AsyncMock();monkeypatch.setattr(m,'collect_account_risk',collect)
    obj=job(tmp_path)
    for row in [mixed,base,mixed,base]:
        collect.return_value=deepcopy(row)
        assert (await obj.sample_risk())['reasons']==row['reasons']
        clock[0]+=60
    assert obj.messenger.send_alert.await_count==1
    assert len(list((tmp_path/'risk-health').rglob('*.json')))==4
    obj=job(tmp_path)  # no duplicate after restart
    collect.return_value=mixed
    await obj.sample_risk();obj.messenger.send_alert.assert_not_awaited()
    collect.return_value=dict(base,unresolved_sampling_gap_through_ms=1796462630769)
    clock[0]+=60
    await obj.sample_risk();obj.messenger.send_alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_race_restarts_whole_capture_once(tmp_path,monkeypatch):
    import shared.accounting.classic_attribution as a
    from ai_tuner.monitor.classic_account_risk import ClassicPolicyChanged
    obj=job(tmp_path);obj.classic=True
    old=SimpleNamespace(receipt_sha256='a'*64,revision=2)
    new=SimpleNamespace(receipt_sha256='b'*64,revision=3)
    monkeypatch.setattr(m,'read_history_acceptance',AsyncMock(side_effect=[old,new]))
    reconcile=AsyncMock(side_effect=[{'receipt_sha256':old.receipt_sha256},{'receipt_sha256':new.receipt_sha256}])
    monkeypatch.setattr(a,'reconcile_classic_attribution',reconcile)
    collect=AsyncMock(side_effect=[ClassicPolicyChanged(),{'status':'VERIFIED_WITH_ACCEPTED_HISTORY','reasons':[]}])
    monkeypatch.setattr(m,'collect_classic_risk',collect)
    r=await obj._capture_classic_risk(obj.budget)
    assert r['status']=='VERIFIED_WITH_ACCEPTED_HISTORY'
    assert collect.await_count==2 and reconcile.await_count==2
    assert collect.await_args_list[1].kwargs['expected_receipt_sha256']==new.receipt_sha256


def test_classic_observation_shadow_is_independent_minute_job(tmp_path):
    obj=job(tmp_path);obj.classic=True
    calls=[]
    m.register_evidence_jobs(SimpleNamespace(add_job=lambda *a,**kw:calls.append((a,kw))),obj)
    shadow=[(a,k) for a,k in calls if k['id']=='classic_observation_shadow']
    assert len(shadow)==1 and shadow[0][1]['minutes']==1
    assert shadow[0][1]['max_instances']==1


@pytest.mark.asyncio
async def test_event_collection_restarts_retries_failed_new_issue_and_preserves_gap(tmp_path, monkeypatch):
    clock=[1000.0]
    monkeypatch.setattr(m.time,'time',lambda:clock[0])
    gap=dict(status='BLOCKED_DATA',reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234)
    obj=job(tmp_path)
    await obj._notify_risk(gap)
    checkpoint=json.loads((tmp_path/'account-risk-incident.json').read_text())
    assert checkpoint['version']==2
    assert '事件编号' in obj.messenger.send_alert.await_args.args[1]
    clock[0]+=60
    await obj._notify_risk(dict(status='BLOCKED_DATA',reasons=['classic_risk_collection_failed:TimeoutError']))
    obj=job(tmp_path)
    mixed=dict(gap,reasons=['classic_sampling_gap','account_identity_mismatch'])
    obj.messenger.send_alert.return_value=False
    await obj._notify_risk(mixed)
    obj.messenger.send_alert.return_value=True
    await obj._notify_risk(mixed)
    assert obj.messenger.send_alert.await_count==2
    assert obj.messenger.send_alert.await_args_list[0].args==obj.messenger.send_alert.await_args_list[1].args
    await obj._notify_risk(gap)
    assert obj.messenger.send_alert.await_count==2


@pytest.mark.asyncio
async def test_notice_lock_skips_competing_sender_without_blocking_event_loop(tmp_path):
    import asyncio
    obj=job(tmp_path);other=job(tmp_path)
    entered=asyncio.Event();release=asyncio.Event()
    async def send(*args,**kwargs):
        entered.set()
        await release.wait()
        return True
    obj.messenger.send_alert.side_effect=send
    risk=dict(status='BLOCKED_DATA',reasons=['account_identity_mismatch'])
    first=asyncio.create_task(obj._notify_risk(risk))
    await entered.wait()
    try:
        await asyncio.wait_for(other._notify_risk(risk),.2)
        other.messenger.send_alert.assert_not_awaited()
    finally:
        release.set()
        await first
    await other._notify_risk(risk)
    other.messenger.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_many_recovered_issues_send_one_account_recovery(tmp_path,monkeypatch):
    clock=[1000.0]
    monkeypatch.setattr(m.time,'time',lambda:clock[0])
    obj=job(tmp_path)
    await obj._notify_risk(dict(status='BLOCKED_DATA',reasons=['account_identity_mismatch','owner_conflict']))
    assert obj.messenger.send_alert.await_count==2
    for _ in range(2):
        clock[0]+=60
        await obj._notify_risk(dict(status='VERIFIED', reasons=[], account_id='default',
                                    budget_id='budget', as_of_ms=int(clock[0]*1000)))
    assert obj.messenger.send_alert.await_count==3
    checkpoint=json.loads((tmp_path/'account-risk-incident.json').read_text())
    assert all(row['recovery_delivered'] for row in checkpoint['incidents'].values())


@pytest.mark.asyncio
async def test_send_exception_preserves_pending_receipt_and_releases_lock(tmp_path):
    obj=job(tmp_path)
    obj.messenger.send_alert.side_effect=RuntimeError('transport')
    risk=dict(status='BLOCKED_DATA',reasons=['account_identity_mismatch'])
    with pytest.raises(RuntimeError,match='transport'):
        await obj._notify_risk(risk)
    checkpoint=json.loads((tmp_path/'account-risk-incident.json').read_text())
    assert not next(iter(checkpoint['incidents'].values()))['fault_delivered']
    other=job(tmp_path)
    await other._notify_risk(risk)
    other.messenger.send_alert.assert_awaited_once()
    health=[json.loads(path.read_text()) for path in (tmp_path/'risk-health').rglob('*.json')]
    assert any(not row['notice_delivered'] for row in health)


@pytest.mark.asyncio
async def test_v1_checkpoint_migrates_in_place_without_resending_gap(tmp_path):
    from ai_tuner.monitor.risk_incidents import notification_signature
    risk=dict(status='BLOCKED_DATA',reasons=['classic_sampling_gap'],unresolved_sampling_gap_through_ms=1234)
    (tmp_path/'account-risk-incident.json').write_text(json.dumps(dict(version=1,active_alert=True,
        alert_signature=notification_signature(risk),last_delivered_ms=1000)))
    obj=job(tmp_path)
    await obj._notify_risk(risk)
    obj.messenger.send_alert.assert_not_awaited()
    checkpoint=json.loads((tmp_path/'account-risk-incident.json').read_text())
    assert checkpoint['version']==2 and checkpoint['migrated_from_version']==1


@pytest.mark.asyncio
async def test_shadow_rollout_defaults_to_current_notification_path(tmp_path,monkeypatch):
    obj=job(tmp_path);obj.config['account_risk'].pop('event_notifications_v2')
    legacy=AsyncMock();candidate=AsyncMock()
    monkeypatch.setattr(obj,'_notify_risk_v1',legacy);monkeypatch.setattr(obj,'_notify_risk_v2',candidate)
    await obj._notify_risk({'status':'BLOCKED_DATA'})
    legacy.assert_awaited_once();candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_attribution_policy_change_restarts_pinned_capture_once(tmp_path,monkeypatch):
    import shared.accounting.classic_attribution as a
    obj=job(tmp_path);obj.classic=True
    policy=SimpleNamespace(receipt_sha256='b'*64,revision=3)
    monkeypatch.setattr(m,'read_history_acceptance',AsyncMock(return_value=policy))
    reconcile=AsyncMock(side_effect=[a.ClassicAttributionBlocked('classic_acceptance_changed'),{}])
    monkeypatch.setattr(a,'reconcile_classic_attribution',reconcile)
    collect=AsyncMock(return_value={'status':'VERIFIED_WITH_ACCEPTED_HISTORY'})
    monkeypatch.setattr(m,'collect_classic_risk',collect)
    result=await obj._capture_classic_risk(obj.budget)
    assert result['status']=='VERIFIED_WITH_ACCEPTED_HISTORY' and reconcile.await_count==2
    collect.assert_awaited_once()


@pytest.mark.asyncio
async def test_classic_budget_yield_error_is_classified_as_binance_api_error(tmp_path, monkeypatch):
    """BudgetYieldError 是 BinanceAPIError 子类，应归类为 BinanceAPIError 以便 transient_failure 白名单命中。"""
    from ai_tuner.engine.request_budget import BudgetYieldError
    from ai_tuner.monitor import risk_incidents

    obj = job(tmp_path)
    obj.classic = True
    obj._classic_policy = SimpleNamespace(receipt_sha256='a' * 64)
    monkeypatch.setattr(obj, 'latest_risk', lambda: dict(known_breach=None, max_drawdown_ratio='0.05'))

    # 让 _capture_classic_risk 抛 BudgetYieldError(-1003, ...)
    async def boom(*_a, **_kw):
        raise BudgetYieldError(-1003, 'AI 请求预算等待超时')
    monkeypatch.setattr(obj, '_capture_classic_risk', boom)

    result = await obj.sample_risk()

    # 关键断言：reason 应归类为 BinanceAPIError（异常族）而非 BudgetYieldError（具体类）
    assert result['status'] == 'BLOCKED_DATA'
    assert result['reasons'] == ['classic_risk_collection_failed:BinanceAPIError']
    context = risk_incidents.notice_context(result)
    assert '本地请求预算' in m._budget_notice(context)
    assert 'API 错误码' not in m._budget_notice(context)
    # collection_error_code 仍保留 -1003（BudgetYieldError.code）
    assert result['collection_error_code'] == -1003
    # transient_failure 白名单应命中
    assert risk_incidents.transient_failure(result) is True


@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['deadline', 'yield', 'db', 'cancel'])
async def test_attribution_read_budget_preserves_native_capture_only_on_read_timeout(tmp_path, monkeypatch, error):
    import asyncio
    from shared.accounting import classic_attribution as a
    from ai_tuner.engine import request_budget as budget
    from ai_tuner.monitor.classic_account_risk import apply_attribution_gate
    from ai_tuner.monitor.risk_incidents import notification_signature
    obj = job(tmp_path)
    obj.classic = True
    policy = SimpleNamespace(receipt_sha256='a'*64, revision=3)
    monkeypatch.setattr(m, 'read_history_acceptance', AsyncMock(return_value=policy))
    before = time.monotonic()

    async def reconcile(*args, read_deadline, **kwargs):
        assert before < read_deadline <= time.monotonic() + 38
        assert budget._REQUEST_DEADLINE.get() == read_deadline
        if error == 'yield':
            raise budget.BudgetYieldError(-1003, 'private')
        if error == 'deadline':
            raise a.AttributionReadTimeout('links')
        if error == 'cancel':
            raise asyncio.CancelledError()
        raise asyncio.TimeoutError('private')

    async def capture(*args, attribution, expected_receipt_sha256):
        assert before + 44 < budget._REQUEST_DEADLINE.get() <= time.monotonic() + 45
        assert expected_receipt_sha256 == policy.receipt_sha256
        assert attribution['ready'] is False and not attribution.get('coverage_end_ms')
        return apply_attribution_gate(dict(account_id='default', acceptance_sha256=policy.receipt_sha256,
            as_of_ms=123456, financial_evidence_verified=True, status='BLOCKED_DATA',
            unresolved_sampling_gap_through_ms=123, reasons=['classic_sampling_gap']), attribution)

    monkeypatch.setattr(a, 'reconcile_classic_attribution', reconcile)
    collect = AsyncMock(side_effect=capture)
    monkeypatch.setattr(m, 'collect_classic_risk', collect)
    if error == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await obj.sample_risk()
        collect.assert_not_awaited()
        return
    result = await obj.sample_risk()
    assert 'private' not in json.dumps(result) and result['status'] == 'BLOCKED_DATA'
    if error == 'db':
        collect.assert_not_awaited()
        assert result['reasons'] == ['classic_risk_collection_failed:TimeoutError']
    else:
        assert result['financial_evidence_verified'] and result['as_of_ms'] == 123456
        assert 'current_income_attribution_pending' in result['reasons']
        assert result['income_attribution']['reason'] == 'classic_attribution_read_timeout'
        assert notification_signature(result) == notification_signature(dict(result,
            reasons=['classic_sampling_gap'], income_attribution=None))


@pytest.mark.asyncio
async def test_policy_unavailable_does_not_clear_breach(tmp_path, monkeypatch):
    obj = job(tmp_path)
    obj.classic = True
    m.atomic_report(tmp_path / 'account-risk-latest.json', dict(
        account_id='default', status='SAFETY_REVIEW', budget_id='default-classic-3',
        as_of_ms=1, known_breach={'id':'b'}, max_drawdown_ratio='.06', limit_ratio='0.05'))
    monkeypatch.setattr(m, 'read_history_acceptance', AsyncMock(return_value=None))
    monkeypatch.setattr(m, 'collect_classic_risk', AsyncMock(return_value=m.classic_budget_block('default')))
    for _ in range(2):
        result = await obj.sample_risk()
        assert result['status'] == 'SAFETY_REVIEW' and result['known_breach'] == {'id':'b'}
        assert result['max_drawdown_ratio'] == '.06' and result['limit_ratio'] == '0.05'


@pytest.mark.asyncio
async def test_native_get_yields_if_cooldown_exceeds_entire_sample(tmp_path, monkeypatch):
    import asyncio
    from ai_tuner.engine import request_budget as budget
    from shared.accounting import classic_attribution as a
    obj = job(tmp_path)
    obj.classic = True
    policy = SimpleNamespace(receipt_sha256='a'*64, revision=3)
    monkeypatch.setattr(m, 'read_history_acceptance', AsyncMock(return_value=policy))
    monkeypatch.setattr(a, 'reconcile_classic_attribution', AsyncMock(return_value={'ready': True}))
    blocked = budget.RequestBudget()
    blocked.blocked_until = time.monotonic() + 61
    entered = []

    async def capture(*args, **kwargs):
        async with blocked.slot("https://fapi.binance.com"):
            entered.append(True)

    monkeypatch.setattr(m, 'collect_classic_risk', capture)
    result = await asyncio.wait_for(obj.sample_risk(), timeout=.4)
    assert result['status'] == 'BLOCKED_DATA' and result['as_of_ms'] is None
    assert result['collection_error_code'] == -1003
    assert result['collection_stage'] == 'native_request_budget'
    assert not entered and not blocked._waiters and budget._REQUEST_DEADLINE.get() is None
    assert blocked.blocked_until > time.monotonic()
    assert not result.get('financial_evidence_verified')
    obj.messenger.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_flat_anchor_cooldown_keeps_completed_batch_and_no_signed_anchor(tmp_path, monkeypatch):
    import asyncio
    from ai_tuner.engine import request_budget as budget
    obj = job(tmp_path)
    obj.classic = True
    blocked = budget.RequestBudget()
    blocked.blocked_until = time.monotonic() + 61
    async def anchor(*args):
        async with blocked.slot("https://fapi.binance.com"):
            raise AssertionError('unexpected admission')
    monkeypatch.setattr(m, 'collect_flat_anchors', anchor)
    monkeypatch.setattr(m, 'collect_entry_activity', AsyncMock(return_value={'batch_complete':True}))
    result = await asyncio.wait_for(obj.sample_activity(), timeout=.4)
    assert result['batch_complete'] and result['flat_anchors_observed'] is None
    assert result['flat_anchor_error'] == 'BudgetYieldError'
    assert not blocked._waiters and budget._REQUEST_DEADLINE.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('cooldown', [37, 60])
async def test_global_cooldown_skips_impossible_uid_without_claiming_readiness(tmp_path, monkeypatch, cooldown):
    from ai_tuner.engine import request_budget as budget
    from shared.accounting import classic_attribution as a
    obj = job(tmp_path)
    obj.classic = True
    guard = budget.binance_api.GlobalRateLimitCooldown()
    monkeypatch.setattr(budget.binance_api, '_global_cooldown', guard)
    await guard.set_cooldown(cooldown)
    monkeypatch.setattr(m, 'read_history_acceptance', AsyncMock(return_value=SimpleNamespace(receipt_sha256='a'*64)))
    reconcile = AsyncMock(return_value={'ready': True})
    monkeypatch.setattr(a, 'reconcile_classic_attribution', reconcile)
    native = AsyncMock(return_value={'status': 'BLOCKED_DATA', 'reasons': ['no_data']})
    monkeypatch.setattr(m, 'collect_classic_risk', native)
    await obj._capture_classic_risk(obj.budget)
    reconcile.assert_not_awaited()
    native.assert_awaited_once()
    attribution = native.await_args.kwargs['attribution']
    assert not attribution['ready'] and attribution['stage'] == 'request_budget'
    assert guard._remaining_seconds() > cooldown-1


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,v2', [('policy', False), ('attribution', True), ('native', False)])
async def test_timeout_health_retains_only_stage_and_timings(tmp_path, monkeypatch, phase, v2):
    import asyncio
    from shared.accounting import classic_attribution as a
    obj = job(tmp_path)
    obj.classic = True
    obj.config['account_risk']['event_notifications_v2'] = v2
    policy = SimpleNamespace(receipt_sha256='a'*64)
    def simulate(name, value):
        return (AsyncMock(side_effect=asyncio.TimeoutError('sensitive-detail'))
                if name == phase else AsyncMock(return_value=value))
    monkeypatch.setattr(m, 'read_history_acceptance', simulate('policy', policy))
    monkeypatch.setattr(a, 'reconcile_classic_attribution', simulate('attribution', {'ready': True}))
    monkeypatch.setattr(m, 'collect_classic_risk', simulate('native', {}))
    result = await obj.sample_risk()
    health = json.loads(next(tmp_path.glob('risk-health/*/*.json')).read_text())
    for row in (result, health):
        assert row['status'] == 'BLOCKED_DATA' and row['collection_stage'] == phase
        assert 0 <= row['sample_timing_ms'][phase] <= row['collection_elapsed_ms']
        assert 'sensitive-detail' not in json.dumps(row)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['local', 'shared'])
@pytest.mark.parametrize('mode', ['success', 'repeat', 'changed', 'expired', 'policy_error'])
async def test_native_budget_yield_reserves_only_one_bound_cycle(tmp_path, monkeypatch, failure, mode):
    from ai_tuner.engine.request_budget import BudgetYieldError
    from shared.accounting import classic_attribution as a
    obj = job(tmp_path)
    obj.classic = True
    policy = SimpleNamespace(receipt_sha256='a'*64, revision=3)
    denied = BudgetYieldError(-1003, 'local') if failure == 'local' else m.egress_budget.Deferred('shared')
    read = AsyncMock(side_effect=[denied if mode == 'policy_error' else policy, policy, policy])
    monkeypatch.setattr(m, 'read_history_acceptance', read)
    reconcile = AsyncMock(return_value={'ready': True})
    monkeypatch.setattr(a, 'reconcile_classic_attribution', reconcile)
    blocked = {'status': 'BLOCKED_DATA', 'reasons': ['pending']}
    native = AsyncMock(side_effect=[blocked if mode == 'policy_error' else denied, denied if mode == 'repeat' else blocked, blocked])
    monkeypatch.setattr(m, 'collect_classic_risk', native)
    first = await obj.sample_risk()
    assert first['status'] == 'BLOCKED_DATA'
    assert first['collection_stage'] == ('policy' if mode == 'policy_error' else 'native_request_budget')
    if mode == 'changed':
        policy.receipt_sha256 = 'b'*64
    if mode == 'expired':
        original = time.monotonic
        monkeypatch.setattr(m, 'time', SimpleNamespace(monotonic=lambda: original()+150, time=time.time))
    assert (await obj.sample_risk())['status'] == 'BLOCKED_DATA'
    second = native.await_args.kwargs['attribution']
    if mode in ('success', 'repeat'):
        assert second['ready'] is False and second['status'] == 'BLOCKED_DATA'
        assert second['pending'] == ['classic_attribution_deferred_for_native']
        assert second['receipt_sha256'] == 'a'*64 and second['account_id'] == 'default'
        assert reconcile.await_count == 1
        from ai_tuner.monitor.classic_account_risk import apply_attribution_gate
        for breach, status in [(None, 'BLOCKED_DATA'), ({'id': 'b'}, 'SAFETY_REVIEW')]:
            snapshot = dict(account_id='default', acceptance_sha256='a'*64, as_of_ms=123,
                            status='VERIFIED', known_breach=breach)
            gated = apply_attribution_gate(snapshot, second)
            assert gated['status'] == status and gated['known_breach'] == breach
            assert 'current_income_attribution_pending' in gated['reasons']
    else:
        assert second['ready']
    await obj.sample_risk()
    assert native.await_args.kwargs['attribution']['ready']


def test_classic_health_only_tracks_verified_process_samples(tmp_path, monkeypatch):
    obj = job(tmp_path)
    assert obj.sampling_health() == 'not_applicable'
    obj.classic = True
    now = [1000]
    monkeypatch.setattr(m.time, 'time', lambda: now[0])
    for stamp in (None, True, -10, 0, 1000001, '999999'):
        obj._record_sample(dict(as_of_ms=stamp, financial_evidence_verified=True))
    obj._record_sample(dict(as_of_ms=999999, financial_evidence_verified=False))
    assert obj.sampling_health() == 'missing'
    obj._record_sample(dict(as_of_ms=1000000, financial_evidence_verified=True))
    obj._record_sample(dict(as_of_ms=10, financial_evidence_verified=True))
    obj._record_sample({})
    now[0] = 1120
    assert obj.sampling_health() == 'fresh'
    now[0] += 1
    assert obj.sampling_health() == 'stale'
    now[0] = 999
    assert obj.sampling_health() == 'stale'


def test_four_classic_samples_leave_room_for_primary_capture(tmp_path,monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    obj=job(tmp_path)
    obj.classic=True
    calls={}
    def register(*args,**kw):
        calls[kw['id']]=kw
    m.register_evidence_jobs(SimpleNamespace(add_job=register),obj)
    base=calls['account_risk']['next_run_time']
    assert calls['account_risk']['minutes']==calls['classic_observation_shadow']['minutes']==1
    assert calls['classic_equity_valuation']['minutes']==5
    # Normal runs of the independent 40s read must finish before the next primary slot.
    assert (calls['classic_observation_shadow']['next_run_time']-base).total_seconds()==15
    assert (calls['classic_equity_valuation']['next_run_time']-base).total_seconds()==50
    assert 'new_coin_recovery' in calls and 'entry_activity' in calls


@pytest.mark.asyncio
async def test_four_estimate_uses_auxiliary_lane(tmp_path,monkeypatch):
    from ai_tuner.engine import request_budget as budget
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    obj=job(tmp_path)
    obj.classic=True
    seen=[]
    async def capture(client):
        seen.append(budget._REQUEST_PRIORITY.get())
        return dict(status='BLOCKED_DATA')
    monkeypatch.setattr(m,'observe_classic_equity',capture)
    await obj.sample_equity_valuation()
    assert seen==[budget.OBSERVATION_PRIORITY]
    assert budget._REQUEST_PRIORITY.get()==budget.DEFAULT_PRIORITY


@pytest.mark.asyncio
async def test_expiry_read_only_retry_and_revision(tmp_path, monkeypatch):
    from shared.live_portfolio import MAIN
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    obj=job(tmp_path)
    obj.classic=True
    now=datetime(2026,12,20,tzinfo=BEIJING)
    rows=[dict(strategy_id=k,revision=6,checked_at=now,effective_at=now-m.timedelta(days=1),
               expires_at=now+m.timedelta(hours=hours)) for k,hours in zip(MAIN,[168,169,24])]
    obj.db=SimpleNamespace(fetch_all=AsyncMock(return_value=rows))
    obj.messenger.send_alert.side_effect=[False,True,True,True,True,True]
    states=await obj.check_entry_expiry()
    assert set(states)=={MAIN[0],MAIN[2]}
    assert obj.db.fetch_all.call_args.args[1:]==('default',list(MAIN))
    await obj.check_entry_expiry()
    await obj.check_entry_expiry()
    assert obj.messenger.send_alert.await_count==3
    rows[0]['revision']=7
    await obj.check_entry_expiry()
    assert obj.messenger.send_alert.await_count==4
    rows[0]['checked_at']=now+m.timedelta(hours=120)
    assert '48' in (await obj.check_entry_expiry())[MAIN[0]]['stage']
    rows[0]['checked_at']=rows[0]['expires_at']
    assert (await obj.check_entry_expiry())[MAIN[0]]['stage']=='已到期'
    assert obj.messenger.send_alert.await_count==6


@pytest.mark.asyncio
async def test_expiry_missing_and_db_failure(tmp_path):
    obj=job(tmp_path)
    obj.db=SimpleNamespace(fetch_all=AsyncMock(return_value=[]))
    assert len(await obj.check_entry_expiry())==3
    obj.db.fetch_all.side_effect=TimeoutError()
    assert 'database' in await obj.check_entry_expiry()
    assert obj.messenger.send_alert.await_count==4


@pytest.mark.asyncio
async def test_expiry_one_failure_does_not_suppress_others(tmp_path):
    obj=job(tmp_path)
    obj.db=SimpleNamespace(fetch_all=AsyncMock(return_value=[]))
    obj.messenger.send_alert.side_effect=[TimeoutError(),True,True,True]
    with pytest.raises(RuntimeError, match='btc_eth'):
        await obj.check_entry_expiry()
    assert obj.messenger.send_alert.await_count==3
    await obj.check_entry_expiry()
    assert obj.messenger.send_alert.await_count==4


def test_budget_notification_does_not_guess_source_or_expose_raw_error():
    from ai_tuner.monitor.risk_incidents import notice_context
    unknown=notice_context(dict(collection_error_code=-1003,local_budget_yield='raw error'))
    assert '本地请求预算' not in m._budget_notice(unknown)
    assert '-1003' in m._budget_notice(unknown) and 'raw error' not in str(unknown)
    reason=dict(reason='classic_attribution_read_timeout',stage='request_budget')
    assert '请求预算' in m._budget_notice(notice_context(dict(income_attribution=reason)))
    reason['stage']='positions'
    assert m._budget_notice(notice_context(dict(income_attribution=reason)))==''


@pytest.mark.asyncio
@pytest.mark.parametrize('v2',[False,True])
@pytest.mark.parametrize('local',[False,True])
async def test_safe_budget_origin_survives_health_report(tmp_path,v2,local):
    obj=job(tmp_path)
    obj.classic=True
    obj.config['account_risk']['event_notifications_v2']=v2
    await obj._notify_risk(dict(status='BLOCKED_DATA',account_id='default',budget_id='budget',
        reasons=['classic_risk_collection_failed:BinanceAPIError'],collection_error_code=-1003,
        local_budget_yield=local,raw_error='not_for_health_log'))
    raw=next(tmp_path.glob('risk-health/*/*.json')).read_text()
    row=json.loads(raw)
    assert row['local_budget_yield'] is local and row['collection_error_code']==-1003
    assert row['attribution_budget_yield'] is False and 'not_for_health_log' not in raw
