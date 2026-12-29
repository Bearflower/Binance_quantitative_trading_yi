"""只用合成回执，覆盖本地候选回放及隔离落盘。"""
from copy import deepcopy
import json

import pytest

from ai_tuner.monitor.classic_income_windows import _binding, _canonical, _digest
from ai_tuner.monitor.observation_clock import clock_fields
from ai_tuner.tests.test_classic_observation_evaluator import T, UID, inputs, seal
from scripts.ops import classic_candidate_replay as replay

FIRST_END = T + 7
SECOND_END = FIRST_END + 60_000
NOW = SECOND_END + 1_000
START = T - 60_000


def observation(at):
    raw, _, _, _, attribution = inputs()
    raw.update(request_started_at_ms=at - 1000, observed_at_ms=at,
               snapshot_checks_passed=True, reasons=[], credential_fingerprint='c' * 64,
               identity_source='signed:GET /api/v3/account', wallet_balance_usdt='100',
               margin_balance_usdt='103', unrealized_pnl_usdt='3', available_balance_usdt='95')
    raw.update(clock_fields((at - 2004, at - 2000, 1000, 1004, at - 2002),
                            at - 1000, at, 2004, 3004))
    assert raw['clock_bounds']['offset_upper_ms'] == 7
    attribution['coverage_end_ms'] = at + 7
    return dict(raw=seal(raw, 'sample_id'), attribution=attribution)


def event(at, kind='TRANSFER', amount='0', identifier=1):
    return dict(time=at, incomeType=kind, tranId=identifier, asset='USDT',
                income=amount, info='原始字段')


def window(left, right, *rows):
    return seal(dict(schema_version=1, binding=_binding('default', UID), bounds='inclusive',
                     coverage_start_ms=left, coverage_end_ms=right,
                     request_started_at_ms=right + 5, observed_at_ms=right + 6,
                     timestamp_source='local_response_received', shadow_only=True,
                     financial_evidence_verified=False, native_coverage_complete=True,
                     raw_rows=list(rows), raw_rows_sha256=_digest(list(rows))), 'window_id')


@pytest.fixture
def case():
    _, _, prior, policy, _ = inputs()
    prior.update(policy_revision=policy['revision'], policy_receipt_sha256=policy['receipt_sha256'],
                 unresolved_sampling_gaps=[])
    anchor = dict(schema_version=1, policy=policy, prior=seal(prior, 'evaluation_id'))
    bundle = dict(schema_version=1, observations=[observation(T), observation(T + 60_000)],
                  income_windows=[window(START + 1, FIRST_END), window(FIRST_END + 1, SECOND_END)])
    return anchor, bundle


def test_exact_open_left_interval_unfiltered_history_and_fixed_replay(case):
    anchor, bundle = case
    transfer = event(START + 1, amount='2')
    fee = event(START + 1, 'COMMISSION', '-2')
    zero = event(T - 2000, 'UNCLASSIFIED', identifier=2)
    first = window(START, FIRST_END, event(START, identifier=3), transfer, fee, zero)
    bundle['income_windows'][0] = first
    copy = deepcopy(case)
    report = replay.replay(anchor, bundle, now_ms=NOW)
    assert report == replay.replay(anchor, bundle, now_ms=NOW)
    assert copy == case
    assert report['chain_complete'] and report['candidate_only'] and not report['production_verified']
    assert report['now_ms'] == NOW and report['anchor_sha256'] == _digest(anchor)
    assert report['bundle_sha256'] == _digest(bundle)
    first_step, second_step = report['steps']
    income = first_step['income_window']
    assert income['start_exclusive_ms'] == START and income['end_inclusive_ms'] == FIRST_END
    assert income['window_ids'] == [first['window_id']]
    assert income['events'] == [fee, transfer, zero]
    assert not income['filtered'] and income['complete']
    assert income['evidence_sha256'] == _digest({k: v for k, v in income.items() if k != 'evidence_sha256'})
    state = first_step['result']['state']
    assert state['income_evidence_sha256'] == income['evidence_sha256']
    assert state['predecessor_id'] == anchor['prior']['evaluation_id']
    assert state['cumulative_net_transfer_usdt'] == '2' and state['cumulative_income_usdt'] == '-2'
    assert second_step['result']['state']['predecessor_id'] == state['evaluation_id']
    assert second_step['income_window']['start_exclusive_ms'] == FIRST_END
    assert second_step['result']['status'] == 'VERIFIED_CANDIDATE'
    assert second_step['result']['candidate_only'] is True
    assert report['replay_id'] == _digest({k: v for k, v in report.items() if k != 'replay_id'})


@pytest.mark.parametrize('field,value', [
    ('policy_revision', 4), ('policy_revision', 3.0), ('policy_receipt_sha256', 'f' * 64),
    ('account_id', 'other'), ('uid_sha256', 'e' * 64), ('baseline_time_ms', T - 1234),
    ('baseline_equity_usdt', '99'), ('financial_evidence_verified', False),
])
def test_independently_pinned_prior_cannot_cross_binding(case, field, value):
    prior = case[0]['prior']
    prior[field] = value
    seal(prior, 'evaluation_id')
    with pytest.raises(ValueError):
        replay.replay(*case, now_ms=NOW)


@pytest.mark.parametrize('field', ['known_breach', 'unresolved_sampling_gaps', 'evaluation_id',
                                   'policy_receipt_sha256', 'policy_revision'])
def test_missing_history_never_bootstraps(case, field):
    prior = case[0]['prior']
    prior.pop(field)
    if field != 'evaluation_id':
        seal(prior, 'evaluation_id')
    with pytest.raises(ValueError):
        replay.replay(*case, now_ms=NOW)


def test_stale_candidates_and_incomplete_attribution_are_never_promoted(case):
    case[1]['observations'][1]['attribution'].pop('pending')
    first, second = replay.replay(*case, now_ms=NOW + 300_000)['steps']
    assert first['result']['status'] == 'VERIFIED_CANDIDATE'
    assert not first['result']['current_eligible'] and not first['result']['observation_fresh']
    assert second['result']['reasons'] == ['attribution_unverified']
    assert second['result']['state'] and not second['result']['current_eligible']


def test_risk_latches_survive_every_step(case):
    prior = case[0]['prior']
    prior.update(known_breach=dict(account_id='default', max_drawdown_ratio='.08'),
                 unresolved_sampling_gaps=[dict(earliest_previous_ms=T-800000, latest_current_ms=T-400000)])
    seal(prior, 'evaluation_id')
    case[1]['observations'][0].pop('attribution')
    report = replay.replay(*case, now_ms=NOW)
    assert report['chain_complete']
    assert 'attribution_unverified' in report['steps'][0]['result']['reasons']
    for step in report['steps']:
        result = step['result']
        assert result['status'] == 'PENDING_VERIFICATION' and not result['current_eligible']
        assert result['state']['known_breach'] == prior['known_breach']
        assert result['state']['unresolved_sampling_gaps'] == prior['unresolved_sampling_gaps']


@pytest.mark.parametrize('failure', ['upper', 'coverage', 'overlap', 'v1', 'clock', 'digest', 'order'])
def test_no_successor_stops_at_first_failure_in_original_order(case, failure):
    bundle = case[1]
    windows = bundle['income_windows']
    raw = bundle['observations'][0]['raw']
    if failure == 'upper':
        windows[0] = window(START + 1, FIRST_END, event(FIRST_END))
    elif failure == 'coverage':
        windows[0] = window(START + 2, FIRST_END)
    elif failure == 'overlap':
        windows.append(window(START + 1, FIRST_END, event(START + 2)))
    elif failure == 'v1':
        raw['schema_version'] = 1
        raw.pop('clock_evidence')
        raw.pop('clock_bounds')
        seal(raw, 'sample_id')
    elif failure == 'clock':
        raw['clock_bounds']['offset_upper_ms'] -= 1
        seal(raw, 'sample_id')
    elif failure == 'digest':
        windows[0]['raw_rows_sha256'] = '0' * 64
    else:
        bundle['observations'].reverse()
    report = replay.replay(*case, now_ms=NOW)
    assert not report['chain_complete']
    assert len(report['steps']) == (2 if failure == 'order' else 1)
    assert report['steps'][0]['sample_id'] == bundle['observations'][0]['raw']['sample_id']
    last = report['steps'][-1]['result']
    assert last['state'] is None and last['reasons'] and not last['current_eligible']
    if failure == 'upper':
        assert last['reasons'] == ['snapshot_cashflow_overlap']


def test_cross_window_same_identity_even_on_zero_amount_and_str_id(case):
    case[1]['income_windows'] = [window(START + 1, FIRST_END, event(START + 1)),
                                 window(FIRST_END + 1, SECOND_END, event(FIRST_END + 1, identifier='1'))]
    report = replay.replay(*case, now_ms=NOW)
    assert not report['chain_complete']
    assert report['steps'][0]['result']['state']
    assert report['steps'][1]['result']['state'] is None
    assert report['steps'][1]['result']['reasons'] == ['cross_window_income_duplicate']


def test_cli_isolated_atomic_idempotence_and_rejection(tmp_path, case, capsys):
    anchor, bundle = tmp_path / 'anchor.json', tmp_path / 'bundle.json'
    anchor.write_bytes(_canonical(case[0]))
    bundle.write_bytes(_canonical(case[1]))
    out = tmp_path / 'out'
    args = ['--anchor', str(anchor), '--bundle', str(bundle), '--output-dir', str(out), '--now-ms', str(NOW)]
    assert replay.main(args) == 0
    target, = out.glob('classic-candidate-replays/*.json')
    inode = target.stat().st_ino
    assert target.stat().st_mode & 0o077 == 0
    assert replay.main(args) == 0 and target.stat().st_ino == inode
    target.write_bytes(b'conflict')
    assert replay.main(args) == 2 and target.read_bytes() == b'conflict'
    assert not list(tmp_path.rglob('.pending-*'))
    assert anchor.read_bytes() == _canonical(case[0]) and bundle.read_bytes() == _canonical(case[1])
    for data in [b'{"a":0,"a":1}', b'{"bad":NaN}', b' ' * (replay.MAX_BUNDLE_BYTES + 1)]:
        bundle.write_bytes(data)
        assert replay.main(args) == 2
    assert UID not in capsys.readouterr().out


def test_ordered_batch_limits_and_explicit_time(case):
    with pytest.raises(ValueError):
        replay.replay(*case, now_ms=True)
    case[1]['observations'] *= replay.MAX_STEPS
    with pytest.raises(ValueError):
        replay.replay(*case, now_ms=NOW)


def test_overlapping_receipts_keep_both_ids_and_one_event(case):
    row = event(START + 2)
    left = window(START + 1, T - 1, row)
    right = window(START + 2, FIRST_END, row)
    case[1]['income_windows'][:1] = [right, left]
    report = replay.replay(*case, now_ms=NOW)
    assert report['chain_complete']
    income = report['steps'][0]['income_window']
    assert income['window_ids'] == [left['window_id'], right['window_id']]
    assert income['events'] == [row]


def test_real_gap_and_old_result_survive_replay_at_different_time(case):
    bundle = case[1]
    bundle['observations'][1] = observation(T + 400_000)
    bundle['income_windows'][1] = window(FIRST_END + 1, T + 400_007)
    earlier = replay.replay(*case, now_ms=T + 401_000)
    later = replay.replay(*case, now_ms=T + 600_000)
    assert earlier['replay_id'] != later['replay_id']
    result = later['steps'][1]['result']
    assert result['state'] == earlier['steps'][1]['result']['state']
    assert result['state']['unresolved_sampling_gaps'][0]['latest_current_ms'] == T + 400_007
    assert not result['observation_fresh'] and not result['current_eligible']


@pytest.mark.parametrize('failure', ['receipt_future', 'rows', 'windows', 'anchor_changed'])
def test_rejected_input_batch(case, failure, monkeypatch):
    if failure == 'receipt_future':
        case[1]['income_windows'][0]['observed_at_ms'] = NOW + 1
    elif failure == 'rows':
        monkeypatch.setattr(replay, 'MAX_ROWS', 0)
        case[1]['income_windows'][0] = window(START + 1, FIRST_END, event(START + 1))
    elif failure == 'windows':
        monkeypatch.setattr(replay, 'MAX_WINDOWS', 1)
    else:
        case[0]['prior']['max_drawdown_ratio'] = '.01'
    with pytest.raises(ValueError):
        replay.replay(*case, now_ms=NOW)


def test_future_snapshot_rejected_even_if_observation_digest_valid(case):
    case[1]['observations'][0] = observation(NOW + 1)
    report = replay.replay(*case, now_ms=NOW)
    assert len(report['steps']) == 1 and not report['chain_complete']
    assert report['steps'][0]['result']['reasons'] == ['observation_invalid_or_future']


def test_cli_partial_prefix_never_skips_a_failed_step(tmp_path, case):
    case[1]['income_windows'].pop()
    case[1]['observations'].append(observation(T + 120_000))
    anchor, bundle = tmp_path / 'anchor', tmp_path / 'bundle'
    anchor.write_bytes(_canonical(case[0]))
    bundle.write_bytes(_canonical(case[1]))
    args = ['--anchor', str(anchor), '--bundle', str(bundle),
            '--output-dir', str(tmp_path), '--now-ms', str(NOW)]
    assert replay.main(args) == 1
    report, = tmp_path.glob('classic-candidate-replays/*.json')
    result = json.loads(report.read_bytes())
    assert len(result['steps']) == 2 and result['input_count'] == 3
    assert result['steps'][0]['result']['state']
    assert result['steps'][1]['result']['reasons'] == ['classic_income_coverage_gap']
    assert not list(tmp_path.rglob('classic-income-windows'))


@pytest.mark.parametrize('fields', [dict(coverage_end_ms=NOW+1), dict(observed_at_ms=NOW+1),
                                     dict(observed_at_ms=SECOND_END-1), dict(observed_at_ms=True)])
def test_future_attribution_cannot_promote_earlier_candidate(case,fields):
    case[1]['observations'][-1]['attribution'].update(fields)
    result = replay.replay(*case, now_ms=NOW)['steps'][-1]['result']
    assert not result['current_eligible'] and result['state']
    assert 'attribution_unverified' in result['reasons']
