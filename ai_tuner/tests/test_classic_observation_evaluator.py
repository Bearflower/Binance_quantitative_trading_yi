"""Pure phase-2 candidates never relabel or promote phase-1 observations."""
import copy
import hashlib
import json

import pytest

T = 1_800_000_000_000
UID = 'a' * 64


def seal(record, key):
    record[key] = hashlib.sha256(json.dumps({k: v for k, v in record.items() if k != key},
        sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return record


def inputs():
    policy = dict(account_id='default', uid_sha256=UID, revision=3, receipt_sha256='b'*64,
        baseline_time_ms=T-1000000, baseline_equity_usdt='100', risk_limit_ratio='.05')
    prior = seal(dict(account_id='default', uid_sha256=UID, baseline_time_ms=T-1000000,
        baseline_equity_usdt='100', processed_through_ms=T-60000,
        observation_interval=dict(earliest_ms=T-61000, latest_ms=T-60000),
        cumulative_income_usdt='0', cumulative_net_transfer_usdt='0', wallet_balance_usdt='100',
        high_water_adjusted_equity_usdt='105', max_drawdown_ratio='.03', known_breach=None,
        financial_evidence_verified=True), 'evaluation_id')
    snapshot = dict(totalWalletBalance='100', totalMarginBalance='103', totalUnrealizedProfit='3',
                    availableBalance='95', assets=[dict(asset='USDT', walletBalance='100', unrealizedProfit='3')])
    raw = dict(schema_version=2, account_id='default', uid_sha256=UID, account_mode='classic',
        status='PENDING_VERIFICATION', shadow_only=True, financial_evidence_verified=False,
        source='signed:GET /fapi/v3/account', request_started_at_ms=T-1000, observed_at_ms=T,
        timestamp_source='local_response_received', raw_snapshot=snapshot,
        raw_snapshot_sha256=hashlib.sha256(json.dumps(snapshot,sort_keys=True,separators=(',', ':')).encode()).hexdigest(),
        clock_bounds=dict(offset_lower_ms=-10, offset_upper_ms=10, measured_at_ms=T-2000,
            source='public:GET /fapi/v1/time', source_sha256='c'*64,
            monotonic_elapsed_ms=1000))
    seal(raw,'sample_id')
    income = seal(dict(account_id='default', uid_sha256=UID, source='signed:GET /fapi/v1/income',
        filtered=False, complete=True, start_exclusive_ms=T-60000, end_inclusive_ms=T+10,
        events=[]), 'evidence_sha256')
    attribution = dict(account_id='default', uid_sha256=UID, receipt_sha256='b'*64, ready=True,
        coverage_start_ms=T-1000000, coverage_end_ms=T+10, pending=[], rejected=[], evidence_sha256='d'*64)
    return raw, income, prior, policy, attribution


def evaluate(raw, income, prior, policy, attribution, now_ms=T+500):
    from ai_tuner.monitor.classic_observation_evaluator import evaluate_classic_observation
    return evaluate_classic_observation(raw, income, prior, policy, now_ms=now_ms, attribution=attribution)


def set_money(raw, wallet, margin, pnl):
    raw['raw_snapshot'].update(totalWalletBalance=wallet,totalMarginBalance=margin,totalUnrealizedProfit=pnl)
    raw['raw_snapshot']['assets'][0].update(walletBalance=wallet, unrealizedProfit=pnl)
    raw['raw_snapshot_sha256']=hashlib.sha256(json.dumps(raw['raw_snapshot'],sort_keys=True,separators=(',', ':')).encode()).hexdigest()
    seal(raw,'sample_id')


def test_valid_candidate_keeps_interval_and_original_highwater_without_mutation():
    args=inputs(); before=copy.deepcopy(args)
    result=evaluate(*args)
    assert result['status']=='VERIFIED_CANDIDATE' and result['candidate_only'] is True
    assert result['current_eligible'] is True
    assert result['observation_interval']==dict(earliest_ms=T-1010,latest_ms=T+10)
    assert result['evaluated_at_ms']==T+500 and result['observed_at_ms']==T
    assert 'as_of_ms' not in result
    assert result['state']['high_water_adjusted_equity_usdt']=='105'
    assert result['state']['max_drawdown_ratio']=='0.03'
    assert result['state']['cumulative_income_usdt']=='0'
    assert args==before


def test_phase1_missing_clock_bounds_is_never_promoted():
    args=inputs(); args[0].pop('clock_bounds');args[0]['schema_version']=1;seal(args[0],'sample_id')
    result=evaluate(*args)
    assert result['status']=='PENDING_VERIFICATION' and result['state'] is None
    assert 'observation_clock_bounds_required' in result['reasons']


@pytest.mark.parametrize('field', ['sample_id','raw_snapshot_sha256'])
def test_corrupted_observation_hash_blocks(field):
    args=inputs();args[0][field]='e'*64
    if field!='sample_id':seal(args[0],'sample_id')
    assert evaluate(*args)['state'] is None


def test_same_millisecond_distinct_events_and_transfer_preserve_cashflow_adjustment():
    raw,income,prior,policy,attribution=inputs()
    income['events']=[dict(time=T-30000,incomeType='REALIZED_PNL',tranId=1,asset='USDT',income='2'),
        dict(time=T-30000,incomeType='COMMISSION',tranId=1,asset='USDT',income='-1'),
        dict(time=T-30000,incomeType='TRANSFER',tranId=2,asset='USDT',income='100')]
    seal(income,'evidence_sha256');set_money(raw,'201','203','2')
    result=evaluate(raw,income,prior,policy,attribution)
    assert result['state']['cumulative_income_usdt']=='1'
    assert result['state']['cumulative_net_transfer_usdt']=='100'
    assert result['state']['adjusted_equity_usdt']=='103'
    assert result['state']['high_water_adjusted_equity_usdt']=='105'


def test_net_zero_events_inside_observation_interval_remain_ambiguous():
    args=inputs();args[1]['events']=[dict(time=T-500,incomeType='TRANSFER',tranId=1,asset='USDT',income='10'),
        dict(time=T-500,incomeType='TRANSFER',tranId=2,asset='USDT',income='-10')]
    seal(args[1],'evidence_sha256')
    result=evaluate(*args)
    assert result['state'] is None and 'snapshot_cashflow_overlap' in result['reasons']


@pytest.mark.parametrize('case', ['unknown','non_usdt','duplicate','incomplete','filtered','missing_interval'])
def test_incomplete_or_unsupported_native_evidence_never_advances(case):
    args=inputs(); income=args[1]
    event=dict(time=T-30000,incomeType='TRANSFER',tranId=1,asset='USDT',income='1')
    if case=='unknown':event['incomeType']='MYSTERY'
    elif case=='non_usdt':event['asset']='BTC'
    elif case=='incomplete':income['complete']=False
    elif case=='filtered':income['filtered']=True
    elif case=='missing_interval':income['start_exclusive_ms']+=1
    income['events']=[event,event.copy()] if case=='duplicate' else [event]
    seal(income,'evidence_sha256')
    assert evaluate(*args)['state'] is None


def test_late_evaluation_keeps_historical_fact_but_not_current_readiness():
    result=evaluate(*inputs(),now_ms=T+180000)
    assert result['status']=='VERIFIED_CANDIDATE' and result['state'] is not None
    assert result['current_eligible'] is False and result['observation_fresh'] is False
    assert result['observed_at_ms']==T


@pytest.mark.parametrize('field,value',[('account_id','other'),('uid_sha256','f'*64),
    ('baseline_equity_usdt','99'),('processed_through_ms',T+100),('financial_evidence_verified',False)])
def test_wrong_or_unverified_predecessor_never_advances(field,value):
    args=inputs();args[2][field]=value;seal(args[2],'evaluation_id')
    assert evaluate(*args)['state'] is None


def test_known_breach_never_resets_when_current_equity_recovers():
    args=inputs(); args[2]['known_breach']=dict(account_id='default',max_drawdown_ratio='.08',sample_id='e'*64)
    args[2]['max_drawdown_ratio']='.08';seal(args[2],'evaluation_id')
    result=evaluate(*args)
    assert result['state']['known_breach']==args[2]['known_breach']
    assert result['state']['max_drawdown_ratio']=='0.08'
    assert result['current_eligible'] is False


def test_gap_is_not_hidden_by_dense_receive_timestamps():
    args=inputs();args[2]['observation_interval']['earliest_ms']=T-301000;seal(args[2],'evaluation_id')
    result=evaluate(*args)
    assert result['current_eligible'] is False
    assert 'observation_sampling_gap' in result['reasons']


def test_attribution_and_policy_are_required_separately_from_financial_state():
    args=inputs();args[4]['receipt_sha256']='e'*64
    result=evaluate(*args)
    assert result['state'] is not None and result['current_eligible'] is False
    assert result['status']=='PENDING_VERIFICATION'
    assert 'attribution_unverified' in result['reasons']


def test_freshness_uses_earliest_possible_observation_not_response_time():
    args=inputs()
    # Response is fresh, but the server could have sampled before the freshness cutoff.
    args[0]['request_started_at_ms']=T-119000
    args[0]['clock_bounds'].update(measured_at_ms=T-120000,monotonic_elapsed_ms=119000)
    seal(args[0],'sample_id')
    args[2]['processed_through_ms']=T-180000
    args[2]['observation_interval']=dict(earliest_ms=T-181000,latest_ms=T-180000)
    seal(args[2],'evaluation_id')
    args[1]['start_exclusive_ms']=T-180000;seal(args[1],'evidence_sha256')
    result=evaluate(*args,now_ms=T+2000)
    assert result['state'] is not None
    assert result['observation_fresh'] is False and result['current_eligible'] is False


def test_reprocessing_same_inputs_has_same_evaluation_id_even_when_delayed():
    args=inputs()
    first=evaluate(*args)
    later=evaluate(*args,now_ms=T+180000)
    assert first['state']['evaluation_id']==later['state']['evaluation_id']


def test_gap_and_breach_remain_latched_across_a_later_coherent_observation():
    args=inputs()
    args[2]['unresolved_sampling_gaps']=[dict(earliest_previous_ms=T-800000,latest_current_ms=T-400000)]
    args[2]['max_drawdown_ratio']='.08';seal(args[2],'evaluation_id')
    first=evaluate(*args)
    assert first['state']['known_breach'] and first['state']['max_drawdown_ratio']=='0.08'
    assert first['current_eligible'] is False
    assert first['state']['unresolved_sampling_gaps']==args[2]['unresolved_sampling_gaps']


@pytest.mark.parametrize('clock_change',[{'monotonic_elapsed_ms':0}, {'offset_lower_ms':11},
                                         {'measured_at_ms':T+1}])
def test_bad_contemporaneous_clock_proof_blocks(clock_change):
    args=inputs();args[0]['clock_bounds'].update(clock_change);seal(args[0],'sample_id')
    assert evaluate(*args)['state'] is None


@pytest.mark.parametrize('boundary',[T-1010,T+10])
def test_cashflows_at_both_closed_snapshot_boundaries_block(boundary):
    args=inputs();args[1]['events']=[dict(time=boundary,incomeType='TRANSFER',tranId=1,asset='USDT',income='1')]
    seal(args[1],'evidence_sha256')
    assert 'snapshot_cashflow_overlap' in evaluate(*args)['reasons']


@pytest.mark.parametrize('asset_rows', [
    [dict(asset='USDT',walletBalance='100',unrealizedProfit='3'),dict(asset='USDT',walletBalance='100',unrealizedProfit='3')],
    [dict(asset='USDT',walletBalance='99',unrealizedProfit='3')],
    [dict(asset='USDT',walletBalance='100',unrealizedProfit='4')],
    [dict(asset='USDT',walletBalance='100')],
])
def test_single_usdt_row_must_match_account_totals(asset_rows):
    args=inputs();args[0]['raw_snapshot']['assets']=asset_rows
    snapshot=args[0]['raw_snapshot']
    args[0]['raw_snapshot_sha256']=hashlib.sha256(json.dumps(snapshot,sort_keys=True,separators=(',', ':')).encode()).hexdigest()
    seal(args[0],'sample_id')
    result=evaluate(*args)
    assert result['state'] is None and result['current_eligible'] is False


def test_clock_proof_uses_public_time_endpoint_contract():
    args=inputs();args[0]['clock_bounds']['source']='public:GET /fapi/v1/time';seal(args[0],'sample_id')
    assert evaluate(*args)['status']=='VERIFIED_CANDIDATE'


def test_mislabeled_signed_time_endpoint_contract_is_rejected():
    args=inputs();args[0]['clock_bounds']['source']='signed:GET /fapi/v1/time';seal(args[0],'sample_id')
    assert evaluate(*args)['state'] is None
