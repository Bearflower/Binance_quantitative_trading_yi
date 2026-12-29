"""Reconstructed holdings cannot erase losses or turn deposits into profit."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json

import pytest

from ai_tuner.allocation.profit_reconstruction import (
    ReconstructionBlocked, validate_receipt, assess, load_receipt,
)

UID = 'a'*64
CUT = 1795582464000
NOW = 1796200000000


def receipt():
    return dict(kind='reviewed_pm_asset_reconstruction_v1', account_id='default',
        exchange_uid_sha256=UID, cutover_ms=CUT, snapshot_ms=CUT,
        approval_ref='user approved reconstruction 2026-12-03',
        basis='USDT_index_market_value_not_native_pm',
        native_pm_equity_recovered=False, native_available_recovered=False,
        net_usdt='391.65638581', net_sol='0.50104844',
        price_candle=[1795582440000,'68.78622261','68.82620240','68.78479248','68.82479740','0',1795582499999,'0',60,'0','0','0'],
        classic_flat_ms=CUT+100000, classic_open_usdt='391.65638581',
        scope_review=dict(debt_free=True, positions_flat_at_boundary=True,
            no_unrecorded_assets=True, cutover_to_flat_income_usdt='0',
            removed_from_trading_scope=[dict(asset='SOL',quantity='0.50104844')],
            legacy_measurement_uncertainty='Native PM collateral and USD basis unavailable; retain legacy capital and peak without rescaling'),
        evidence={'support':dict(path='support.txt',sha256='b'*64),
                  'index':dict(path='index.json',sha256='c'*64),
                  'flat':dict(path='flat.json',sha256='d'*64),
                  'bridge':dict(path='bridge.json',sha256='e'*64)})


def observation(income='100', flow='0', unrealized='0'):
    base=Decimal('391.65638581'); income=Decimal(income);flow=Decimal(flow);unrealized=Decimal(unrealized)
    wallet=base+income+flow
    return dict(account_id='default', method='classic_fixed_capital_cashflow_adjusted_drawdown_v1',
        as_of_ms=NOW, financial_evidence_verified=True,
        baseline=dict(exchange_time_ms=CUT+100000,equity_usd=str(base),uid_sha256=UID),
        observation=dict(as_of_ms=NOW,observed_at_ms=NOW,uid_sha256=UID,
            coverage_start_ms=CUT+100000,coverage_end_ms=NOW,coverage_complete=True,
            native_source='signed:GET /fapi/v1/income',single_asset_usdt=True,
            wallet_balance_usdt=str(wallet),margin_balance_usdt=str(wallet+unrealized),
            unrealized_pnl_usdt=str(unrealized),cumulative_income_usdt=str(income),
            cumulative_net_transfer_usdt=str(flow)),
        high_water_adjusted_equity_usdt=str(max(base,wallet+unrealized-flow)),
        prior_high_water_adjusted_equity_usdt=str(base),
        income_attribution=dict(ready=True,account_id='default',coverage_end_ms=NOW,receipt_sha256='f'*64),
        acceptance_sha256='f'*64,
        reasons=['previously_verified_account_drawdown_breach'])


def run(*,income='100',flow='0',unrealized='0',peak='500',prior='0',available='200'):
    return assess(validate_receipt(receipt(),'default',UID,CUT), observation(income,flow,unrealized),
        principal='500',legacy_peak=peak,prior_peak=prior,now_ms=NOW,
        live_equity=str(Decimal('391.65638581')+Decimal(income)+Decimal(flow)+Decimal(unrealized)),
        available=available,ratio='.5',minimum='10',
        live_wallet=str(Decimal('391.65638581')+Decimal(income)+Decimal(flow)),live_unrealized=unrealized)


def test_original_loss_is_carried_as_amount_without_rescaling_capital():
    r=run()
    assert r['initial_low']==Decimal('426.12089877')
    assert r['initial_high']==Decimal('426.14164716')
    assert r['principal']==Decimal('500')
    assert r['conservative_profit']==Decimal('26.12089877')
    assert r['suggestion']==Decimal('13.06044938')
    assert r['risk_reasons']==['previously_verified_account_drawdown_breach']


@pytest.mark.parametrize('flow',['1000','-100','0'])
def test_deposits_and_withdrawals_are_not_profit(flow):
    assert run(flow=flow)['conservative_profit']==Decimal('26.12089877')


def test_unrealized_gains_cannot_fund_more_than_realized_net_profit():
    r=run(income='30',unrealized='100')
    assert r['conservative_profit']==Decimal('30')
    assert r['suggestion']==Decimal('15')


def test_negative_realized_net_even_with_valuation_gain_gives_no_advice():
    assert run(income='-1',unrealized='100')['reason']=='not_profitable'


def test_old_peak_and_separate_upper_peak_remain_thresholds():
    assert run(peak='550')['reason']=='not_new_high'
    assert run(prior='526.13')['reason']=='uncertainty_crosses_peak'


def test_suggestion_is_rounded_down_and_capped_by_live_available():
    assert run(available='10.123456789')['suggestion']==Decimal('10.12345678')
    assert run(available='9')['reason']=='below_min_extract'


@pytest.mark.parametrize('key,value',[
    ('exchange_uid_sha256','z'*64),('account_id','other'),('cutover_ms',CUT+1),
    ('snapshot_ms',CUT-1),('net_sol','NaN'),('net_usdt','-1'),
    ('net_sol',True),('native_pm_equity_recovered',True),
    ('native_available_recovered',True),('basis','native_pm_equity'),('approval_ref',''),
])
def test_receipt_invalid_or_mislabelled_fails_closed(key,value):
    p=receipt();p[key]=value
    with pytest.raises(ReconstructionBlocked):validate_receipt(p,'default',UID,CUT)


def test_candle_must_cover_actual_boundary_and_order_ohlc():
    for mutate in (lambda p:p['price_candle'].__setitem__(0,CUT+1),
                   lambda p:p['price_candle'].__setitem__(2,'1'),
                   lambda p:p['scope_review'].__setitem__('positions_flat_at_boundary',False),
                   lambda p:p['scope_review'].__setitem__('cutover_to_flat_income_usdt','1')):
        p=receipt();mutate(p)
        with pytest.raises(ReconstructionBlocked):validate_receipt(p,'default',UID,CUT)


@pytest.mark.parametrize('change',[
    lambda r:r.update(as_of_ms=NOW-120001),
    lambda r:r.update(financial_evidence_verified=False),
    lambda r:r['observation'].update(cumulative_net_transfer_usdt='1'),
    lambda r:r['observation'].update(uid_sha256='b'*64),
    lambda r:r['observation'].update(coverage_complete=False),
    lambda r:r['income_attribution'].update(ready=False),
    lambda r:r['income_attribution'].update(account_id='grid'),
])
def test_unverified_current_cashflow_or_identity_cannot_activate(change):
    o=observation();change(o)
    with pytest.raises(ReconstructionBlocked):
        assess(validate_receipt(receipt(),'default',UID,CUT),o,principal='500',legacy_peak='500',
            prior_peak='0',now_ms=NOW,live_equity='491.65638581',live_wallet='491.65638581',live_unrealized='0',available='200',ratio='.5',minimum='10')


def test_bundle_hash_pin_and_all_original_hashes_are_required(tmp_path):
    p=receipt()
    documents=original_documents(p)
    for kind,e in p['evidence'].items():
        f=tmp_path/e['path'];f.write_text(json.dumps(documents[kind]));e['sha256']=hashlib.sha256(f.read_bytes()).hexdigest()
    f=tmp_path/'receipt.json';f.write_text(json.dumps(p));sha=hashlib.sha256(f.read_bytes()).hexdigest()
    assert load_receipt(f,sha,'default',UID,CUT)['net_sol']=='0.50104844'
    (tmp_path/'support.txt').write_text('modified')
    with pytest.raises(ReconstructionBlocked):load_receipt(f,sha,'default',UID,CUT)


def test_no_parent_path_escape_or_unpinned_receipt(tmp_path):
    p=receipt();p['evidence']['support']['path']='../elsewhere'
    with pytest.raises(ReconstructionBlocked):validate_receipt(p,'default',UID,CUT)
    f=tmp_path/'receipt.json';f.write_text(json.dumps(receipt()))
    with pytest.raises(ReconstructionBlocked):load_receipt(f,'bad','default',UID,CUT)


def test_daily_job_uses_explicit_receipt_without_faking_native_anchors(tmp_path,monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from ai_tuner.allocation.profit_extraction_job import ProfitExtractionJob
    monkeypatch.setenv('DIGEST_OUTBOX_DIR',str(tmp_path))
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS',str(CUT))
    monkeypatch.setenv('PROFIT_RECONSTRUCTION_RECEIPT','/private/receipt.json')
    monkeypatch.setenv('PROFIT_RECONSTRUCTION_SHA256','1'*64)
    monkeypatch.setattr('shared.accounting.equity_bridge.signed_spot_uid_sha256',AsyncMock(return_value=UID))
    native=AsyncMock(side_effect=AssertionError('no raw anchor read or write'))
    monkeypatch.setattr('shared.accounting.equity_bridge.read_anchors',native)
    monkeypatch.setattr('shared.accounting.equity_bridge.read_financial_anchors',native)
    monkeypatch.setattr('ai_tuner.allocation.profit_reconstruction.load_receipt',lambda *a:receipt())
    monkeypatch.setattr('time.time',lambda:NOW/1000)
    db=AsyncMock()
    async def fetch(sql,*args):
        if 'sample_time_ms<' in sql:return None
        if 'classic_account_risk_point' in sql:return {'payload':observation()}
        if args and str(args[0]).endswith(':week'):return None
        if 'MAX(' in sql:return {'value':'0'}
        return {'value':'500'}
    db.fetch_one.side_effect=fetch
    setup_pool(db)
    client=AsyncMock();client.use_unified_account=False
    client.get_account_info.return_value={'totalMarginBalance':'491.65638581','availableBalance':'20','totalWalletBalance':'491.65638581','totalUnrealizedProfit':'0',
        'assets':[{'asset':'USDT','walletBalance':'491.65638581','unrealizedProfit':'0'}]}
    j=ProfitExtractionJob(db,AsyncMock(),client,{'profit_extraction':{'enabled':True,'initial_capital_usdt':500,'extract_ratio':.5,'min_extract_usdt':10}})
    r=asyncio.run(j.run_daily_check())
    assert r['action']=='notified' and r['extract_amount']==13.06044938
    out=json.loads((tmp_path/'profit.json').read_text())
    assert '重建估值' in out['text'] and '500.00' in out['text']
    assert native.await_count==0
    writes=[c.args for c in db.execute.await_args_list]
    assert writes and all('ath_balance:reconstructed:' in str(c[1:]) for c in writes)
    assert all(len(c[1])<=100 for c in writes)
    assert all('account_mode_equity' not in c[0] for c in writes)


def test_uncertain_peak_still_advances_durable_upper_peak_and_no_advice(tmp_path,monkeypatch):
    # Regression at the interval boundary: store the upper bound even on a skip.
    import asyncio
    from unittest.mock import AsyncMock
    from ai_tuner.allocation.profit_extraction_job import ProfitExtractionJob
    monkeypatch.setenv('DIGEST_OUTBOX_DIR',str(tmp_path))
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS',str(CUT))
    monkeypatch.setenv('PROFIT_RECONSTRUCTION_RECEIPT','/private/receipt.json');monkeypatch.setenv('PROFIT_RECONSTRUCTION_SHA256','1'*64)
    monkeypatch.setattr('shared.accounting.equity_bridge.signed_spot_uid_sha256',AsyncMock(return_value=UID))
    monkeypatch.setattr('ai_tuner.allocation.profit_reconstruction.load_receipt',lambda *a:receipt())
    monkeypatch.setattr('time.time',lambda:NOW/1000)
    db=AsyncMock()
    async def fetch(sql,*args):
        if 'sample_time_ms<' in sql:return None
        if 'classic_account_risk_point' in sql:return {'payload':observation()}
        if args and str(args[0]).endswith(':week'):return None
        return {'value':'526.13' if 'MAX(' in sql else '500'}
    db.fetch_one.side_effect=fetch
    setup_pool(db)
    client=AsyncMock();client.use_unified_account=False
    client.get_account_info.return_value={'totalMarginBalance':'491.65638581','availableBalance':'20','totalWalletBalance':'491.65638581','totalUnrealizedProfit':'0',
        'assets':[{'asset':'USDT','walletBalance':'491.65638581','unrealizedProfit':'0'}]}
    j=ProfitExtractionJob(db,AsyncMock(),client,{'profit_extraction':{'enabled':True,'initial_capital_usdt':500}})
    r=asyncio.run(j.run_daily_check())
    assert r['reason']=='uncertainty_crosses_peak'
    assert db.execute.await_count==1
    assert db.execute.await_args.args[2]=='526.14164716'


def test_prior_withdrawals_reduce_remaining_advice_without_turning_into_loss():
    r=run(flow='-25')
    assert r['conservative_profit']==Decimal('26.12089877')
    assert r['suggestion']==Decimal('.56044938')
    assert r['reason']=='below_min_extract'


def setup_pool(db):
    from unittest.mock import MagicMock,AsyncMock
    conn=MagicMock();conn.fetchrow=db.fetch_one;conn.execute=db.execute;conn.fetchval=AsyncMock(return_value=True)
    tx=MagicMock();tx.__aenter__=AsyncMock();tx.__aexit__=AsyncMock(return_value=False);conn.transaction.return_value=tx
    acq=MagicMock();acq.__aenter__=AsyncMock(return_value=conn);acq.__aexit__=AsyncMock(return_value=False)
    db.pool=MagicMock();db.pool.acquire.return_value=acq
    return conn


def original_documents(p):
    c=p['price_candle']
    return {
      'support':dict(net_quantities=dict(USDT=p['net_usdt'],SOL=p['net_sol']),timezone_confirmed=True,
          reported_snapshot_ms_at_second_start=CUT,net_asset_confirmation=dict(verbatim='没有任何负债，都是您的净资产')),
      'index':dict(source=f"https://fapi.binance.com/fapi/v1/indexPriceKlines?pair=SOLUSDT&interval=1m&startTime={c[0]}&endTime={c[6]}&limit=1",response=[c]),
      'flat':dict(end_ms=p['classic_flat_ms'],queries=dict(uid=dict(data=UID),classic_position=dict(data=[]),classic_orders=dict(data=[]),classic_algos=dict(data=[]),classic_account=dict(data=dict(totalWalletBalance=p['net_usdt'],totalMarginBalance=p['net_usdt'],totalUnrealizedProfit='0')))),
      'bridge':dict(account_id='default',uid_sha256=UID,cutover_ms=CUT,classic_flat_ms=p['classic_flat_ms'],positions_flat_at_boundary=True,
          preclose_pm_snapshot=dict(uid_hash=UID,mode='pm',end_ms=CUT-1000,cm=[],liabilities=[],um=[],nonzero_pm_wallets=[dict(asset='USDT',totalWalletBalance=p['net_usdt']),dict(asset='SOL',totalWalletBalance=p['net_sol'])]),
          post_cutover_fills_before_classic_flat=[],post_cutover_economic_income_before_classic_flat=[],
          income_report=dict(account_id='default',start_ms=CUT,end_ms=p['classic_flat_ms'],income_count=0,account_usdt_total='0',id_match_and_coverage_complete=True,coverage_gaps=[],missing_income_fills=[],attribution_conflicts=[],unattributed_count=0),
          sol_transfer=dict(uid_sha256=UID,method='GET',endpoint='/sapi/v1/asset/transfer',type='MARGIN_CMFUTURE',result=dict(total=1,rows=[dict(asset='SOL',status='CONFIRMED',type='MARGIN_CMFUTURE',amount=p['net_sol'],timestamp=CUT+29000,tranId=434834637482)])))
    }


def test_hashed_but_contradictory_original_is_rejected(tmp_path):
    p=receipt();docs=original_documents(p);docs['index']['response'][0]=list(p['price_candle']);docs['index']['response'][0][3]='60'
    for kind,e in p['evidence'].items():
        f=tmp_path/e['path'];f.write_text(json.dumps(docs[kind]));e['sha256']=hashlib.sha256(f.read_bytes()).hexdigest()
    f=tmp_path/'receipt.json';f.write_text(json.dumps(p));sha=hashlib.sha256(f.read_bytes()).hexdigest()
    with pytest.raises(ReconstructionBlocked,match='index_source_mismatch'):load_receipt(f,sha,'default',UID,CUT)


def test_first_activation_below_already_observed_classic_high_never_advises():
    o=observation('308.34361419');o['prior_high_water_adjusted_equity_usdt']='800'
    r=assess(validate_receipt(receipt(),'default',UID,CUT),o,principal='500',legacy_peak='666.77223791',prior_peak='0',now_ms=NOW,live_equity='700',live_wallet='700',live_unrealized='0',available='300',ratio='.5',minimum='10')
    assert r['reason']=='not_new_high' and r['threshold']>Decimal('834')


def test_live_mark_changes_form_conservative_range_but_wallet_changes_block():
    o=observation('100','0','1')
    kwargs=dict(principal='500',legacy_peak='500',prior_peak='0',now_ms=NOW,live_equity='493.65638581',live_wallet='491.65638581',live_unrealized='2',available='30',ratio='.5',minimum='10')
    r=assess(validate_receipt(receipt(),'default',UID,CUT),o,**kwargs)
    assert r['current_low']==Decimal('527.12089877') and r['current_high']==Decimal('528.14164716')
    kwargs['live_wallet']='492.65638581'
    with pytest.raises(ReconstructionBlocked):assess(validate_receipt(receipt(),'default',UID,CUT),o,**kwargs)


def test_real_postgres_transaction_key_size_and_concurrent_claim(tmp_path,monkeypatch):
    """A local isolated cluster, no production credentials or trading calls."""
    import asyncio,subprocess,shutil
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    import asyncpg
    from ai_tuner.allocation.profit_extraction_job import ProfitExtractionJob
    if not all(shutil.which(x) for x in ('initdb','pg_ctl')):
        pytest.skip('local PostgreSQL binaries required')
    import tempfile
    data=tmp_path/'pg';sock=tempfile.mkdtemp(prefix='pg-profit-',dir='/tmp')
    subprocess.run(['initdb','-D',str(data),'-U','profit_test_admin','-A','trust','--no-locale','-E','UTF8'],check=True,capture_output=True)
    subprocess.run(['pg_ctl','-D',str(data),'-l',str(tmp_path/'pg.log'),'-o',f'-F -h "" -k {sock} -p 55443','-w','start'],check=True,capture_output=True)
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS',str(CUT))
    monkeypatch.setenv('PROFIT_RECONSTRUCTION_RECEIPT','/private/receipt.json');monkeypatch.setenv('PROFIT_RECONSTRUCTION_SHA256','1'*64)
    monkeypatch.setattr('shared.accounting.equity_bridge.signed_spot_uid_sha256',AsyncMock(return_value=UID))
    monkeypatch.setattr('ai_tuner.allocation.profit_reconstruction.load_receipt',lambda *a:receipt())
    monkeypatch.setattr('time.time',lambda:NOW/1000)
    async def exercise():
        pool=await asyncpg.create_pool(host=sock,port=55443,user='profit_test_admin',database='postgres',min_size=1,max_size=4)
        try:
            async with pool.acquire() as c:
                await c.execute('CREATE SCHEMA btc_eth; CREATE SCHEMA trading; CREATE TABLE btc_eth.system_state (key varchar(100) PRIMARY KEY,value text,updated_at timestamptz); CREATE TABLE trading.classic_account_risk_point (account_id text,sample_time_ms bigint,payload jsonb);')
                await c.execute("INSERT INTO btc_eth.system_state VALUES ('ath_balance','500',now())")
                await c.execute('INSERT INTO trading.classic_account_risk_point VALUES ($1,$2,$3::jsonb)','default',NOW,json.dumps(observation()))
            client=AsyncMock();client.use_unified_account=False
            client.get_account_info.return_value=dict(totalMarginBalance='491.65638581',totalWalletBalance='491.65638581',totalUnrealizedProfit='0',availableBalance='20',assets=[dict(asset='USDT',walletBalance='491.65638581',unrealizedProfit='0')])
            cfg={'profit_extraction':{'enabled':True,'initial_capital_usdt':500,'extract_ratio':.5,'min_extract_usdt':10}}
            jobs=[ProfitExtractionJob(SimpleNamespace(pool=pool),AsyncMock(),client,cfg) for _ in range(2)]
            for job in jobs:job._publish=AsyncMock()
            results=await asyncio.gather(*(j.run_daily_check() for j in jobs))
            assert sum(r['action']=='notified' for r in results)==1
            async with pool.acquire() as c:
                rows=await c.fetch('SELECT key,value FROM btc_eth.system_state')
                assert all(len(r['key'])<=100 for r in rows)
                assert next(r['value'] for r in rows if r['key']=='ath_balance')=='500'
                assert any(r['key'].endswith(':week') for r in rows)
            # A different receipt must inherit the peak and the same durable week.
            monkeypatch.setenv('PROFIT_RECONSTRUCTION_SHA256','2'*64)
            r=await jobs[0].run_daily_check()
            assert r['action']=='skip' and r['reason']=='not_new_high'
        finally:await pool.close()
    try:asyncio.run(exercise())
    finally:
        subprocess.run(['pg_ctl','-D',str(data),'-m','immediate','-w','stop'],check=True,capture_output=True)
        shutil.rmtree(sock)
