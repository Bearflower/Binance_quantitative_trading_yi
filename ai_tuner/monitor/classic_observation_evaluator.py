"""Pure phase-2 candidate evaluator. NOT a live risk writer or a READY source.

Explicit adapter contract (dicts; never mutate inputs):
* raw: classic-observation schema_version=2, canonical sample_id and raw snapshot
  SHA256; clock_bounds has offset_lower_ms/offset_upper_ms (exchange minus local),
  measured_at_ms, source/source_sha256, monotonic_elapsed_ms. Clock source is
  public:GET /fapi/v1/time (public server time, not a signed account endpoint).
  The clock adapter
  must derive conservative bounds from real probes; a digest is not provenance.
  Phase-1 observations without these contemporaneous bounds are not promotable.
* income_window: unfiltered complete signed income evidence for the exact interval
  (prior.processed_through_ms, current latest possible snapshot time], events in
  Binance raw format, account+UID, canonical evidence_sha256. A trusted adapter
  must establish complete pagination and ingestion integrity before setting
  complete=True. Economic-only DB cursors cannot satisfy this contract.
* policy: validated administrator receipt mapped to account_id, uid_sha256,
  revision, receipt_sha256, baseline_time_ms, baseline_equity_usdt, risk_limit_ratio.
  This pure function does not authenticate administrative approval.
* prior: canonical evaluation_id over the verified financial state, same immutable
  baseline/UID, processed_through_ms, observation_interval, cumulative income and
  transfers, wallet, highwater, maximum drawdown, known_breach. Bootstrap must be
  an independently audited adapter, never fabricated zero history.
* attribution: trusted historical range receipt, same account/UID/policy hash,
  ready=True, no pending/rejected/reason, evidence_sha256, coverage_start_ms and
  coverage_end_ms covering the full baseline-to-observation range.

Hashes detect corruption and key conflicts, not malicious forgery. Persisted
adapters must verify sources/permissions. Financial state can advance without
ownership readiness, as in the existing collector, but this function only emits
candidates. Observation time and evaluation time are always distinct. No accepted
historical gap is inferred here: unresolved gaps propagate until a future explicit
approval-aware adapter implements reviewed interval handling.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import hashlib
import json

from shared.accounting.economic_ledger import INCOME_TYPES

MAX_AGE_MS = 120000
MAX_GAP_MS = 300000
TRANSFER_TYPES = frozenset(('TRANSFER', 'INTERNAL_TRANSFER'))


def _number(value):
    if isinstance(value, bool):
        raise ValueError('invalid_number')
    value = Decimal(str(value))
    if not value.is_finite():
        raise ValueError('invalid_number')
    return value


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def _hex(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _sealed(value, field):
    return isinstance(value, dict) and _hex(value.get(field)) and value[field] == _hash(
        {key: item for key, item in value.items() if key != field})


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def evaluate_classic_observation(raw, income_window, prior, policy, *, now_ms, attribution=None):
    """Return a candidate and optional immutable financial successor; do no I/O.

    VERIFIED_CANDIDATE is deliberately not an accepted live risk status. A stale
    but coherent historical observation retains its state with current_eligible
    False. Invalid financial evidence emits no successor; attribution failures
    and known/history risks retain state but cannot become currently eligible.
    """
    result = dict(status='PENDING_VERIFICATION', candidate_only=True, state=None,
                  current_eligible=False, observation_fresh=False, reasons=[],
                  evaluated_at_ms=now_ms, observed_at_ms=None, observation_interval=None)
    try:
        _require(type(now_ms) is int and now_ms > 0, 'evaluation_time_invalid')
        _require(isinstance(policy, dict), 'policy_invalid')
        account, uid = policy['account_id'], policy['uid_sha256']
        base_time, base = policy['baseline_time_ms'], _number(policy['baseline_equity_usdt'])
        _require(isinstance(account, str) and bool(account.strip()) and _hex(uid)
                 and _hex(policy['receipt_sha256']) and type(policy['revision']) is int
                 and policy['revision'] > 0 and type(base_time) is int and base_time > 0
                 and base > 0 and _number(policy['risk_limit_ratio']) == Decimal('.05'), 'policy_invalid')
        _require(_sealed(raw, 'sample_id'), 'observation_digest_invalid')
        _require(raw.get('schema_version') == 2 and isinstance(raw.get('clock_bounds'), dict),
                 'observation_clock_bounds_required')
        _require(raw.get('account_id') == account and raw.get('uid_sha256') == uid
                 and raw.get('account_mode') == 'classic', 'observation_identity_invalid')
        _require(raw.get('source') == 'signed:GET /fapi/v3/account'
                 and raw.get('timestamp_source') == 'local_response_received'
                 and raw.get('status') == 'PENDING_VERIFICATION' and raw.get('shadow_only') is True
                 and raw.get('financial_evidence_verified') is False, 'observation_source_invalid')
        started, received = raw['request_started_at_ms'], raw['observed_at_ms']
        bounds = raw['clock_bounds']
        low, high = bounds['offset_lower_ms'], bounds['offset_upper_ms']
        measured, elapsed = bounds['measured_at_ms'], bounds['monotonic_elapsed_ms']
        _require(all(type(value) is int for value in (started, received, low, high, measured, elapsed))
                 and started > 0 and 0 <= received-started <= MAX_AGE_MS and low <= high
                 and 0 <= started-measured <= MAX_AGE_MS and elapsed >= 0
                 and abs((received-started)-elapsed) <= 100
                 and bounds.get('source') == 'public:GET /fapi/v1/time'
                 and _hex(bounds.get('source_sha256')), 'observation_clock_bounds_invalid')
        earliest, latest = started+low, received+high
        _require(base_time < earliest <= latest, 'observation_interval_invalid')
        result.update(observed_at_ms=received, observation_interval=dict(earliest_ms=earliest, latest_ms=latest),
                      observation_fresh=(now_ms >= received and now_ms-started <= MAX_AGE_MS))
        snapshot = raw['raw_snapshot']
        _require(isinstance(snapshot, dict) and raw.get('raw_snapshot_sha256') == _hash(snapshot),
                 'snapshot_digest_invalid')
        wallet = _number(snapshot['totalWalletBalance'])
        equity = _number(snapshot['totalMarginBalance'])
        pnl = _number(snapshot['totalUnrealizedProfit'])
        _require(wallet+pnl == equity, 'snapshot_balance_disagrees')
        assets = snapshot['assets']
        _require(isinstance(assets, list) and bool(assets)
                 and all(isinstance(row, dict) for row in assets), 'snapshot_single_usdt_required')
        usdt_rows = [row for row in assets if row.get('asset') == 'USDT']
        _require(len(usdt_rows) == 1, 'snapshot_single_usdt_required')
        _require(_number(usdt_rows[0]['walletBalance']) == wallet
                 and _number(usdt_rows[0]['unrealizedProfit']) == pnl, 'snapshot_asset_totals_disagree')
        _require(all(row.get('asset') == 'USDT' or
                     (_number(row['walletBalance']) == 0 and _number(row['unrealizedProfit']) == 0)
                     for row in assets), 'snapshot_single_usdt_required')
        _require(_sealed(prior, 'evaluation_id') and prior.get('financial_evidence_verified') is True,
                 'predecessor_unverified')
        _require(prior.get('account_id') == account and prior.get('uid_sha256') == uid
                 and prior.get('baseline_time_ms') == base_time
                 and _number(prior['baseline_equity_usdt']) == base, 'predecessor_identity_invalid')
        previous_end = prior['processed_through_ms']
        previous_interval = prior['observation_interval']
        _require(type(previous_end) is int and type(previous_interval['earliest_ms']) is int
                 and type(previous_interval['latest_ms']) is int
                 and base_time <= previous_interval['earliest_ms'] <= previous_end < earliest
                 and previous_interval['latest_ms'] == previous_end, 'predecessor_interval_invalid')
        income, transfers = _number(prior['cumulative_income_usdt']), _number(prior['cumulative_net_transfer_usdt'])
        _require(_number(prior['wallet_balance_usdt']) == base+income+transfers,
                 'predecessor_conservation_invalid')
        peak, maximum = _number(prior['high_water_adjusted_equity_usdt']), _number(prior['max_drawdown_ratio'])
        _require(peak >= base and maximum >= 0, 'predecessor_risk_invalid')
        breach = deepcopy(prior.get('known_breach'))
        if breach is not None:
            _require(isinstance(breach, dict) and breach.get('account_id') == account
                     and _number(breach['max_drawdown_ratio']) >= Decimal('.05'), 'predecessor_breach_invalid')
            maximum = max(maximum, _number(breach['max_drawdown_ratio']))
        _require(_sealed(income_window, 'evidence_sha256'), 'income_digest_invalid')
        _require(income_window.get('account_id') == account and income_window.get('uid_sha256') == uid
                 and income_window.get('source') == 'signed:GET /fapi/v1/income'
                 and income_window.get('complete') is True and income_window.get('filtered') is False
                 and type(income_window.get('start_exclusive_ms')) is int
                 and type(income_window.get('end_inclusive_ms')) is int
                 and income_window['start_exclusive_ms'] == previous_end
                 and income_window['end_inclusive_ms'] == latest, 'income_coverage_incomplete')
        events, seen = income_window['events'], set()
        _require(isinstance(events, list), 'income_events_invalid')
        for event in events:
            stamp, kind, event_id = event['time'], event['incomeType'], event['tranId']
            _require(type(stamp) is int and previous_end < stamp <= latest
                     and isinstance(kind, str) and bool(kind)
                     and type(event_id) in (int, str) and str(event_id).strip(), 'income_event_invalid')
            key = (kind, str(event_id))
            _require(key not in seen, 'income_duplicate')
            seen.add(key)
            amount = _number(event['income'])
            _require(not amount or (event.get('asset') == 'USDT'
                     and kind in frozenset(INCOME_TYPES) | TRANSFER_TYPES), 'income_type_or_asset_unsupported')
            _require(not earliest <= stamp <= latest, 'snapshot_cashflow_overlap')
            if kind in INCOME_TYPES:
                income += amount
            elif kind in TRANSFER_TYPES:
                transfers += amount
        _require(wallet == base+income+transfers, 'wallet_conservation_failed')
        adjusted = equity-transfers
        peak = max(peak, adjusted)
        drawdown = max(Decimal(0), (peak-adjusted)/base)
        maximum = max(maximum, drawdown)
        if maximum >= Decimal('.05') and breach is None:
            breach = dict(account_id=account, sample_id=raw['sample_id'], max_drawdown_ratio=str(maximum),
                          source='classic_observation_candidate')
        gaps = deepcopy(prior.get('unresolved_sampling_gaps', []))
        _require(isinstance(gaps, list) and all(isinstance(gap, dict)
                 and type(gap.get('earliest_previous_ms')) is int
                 and type(gap.get('latest_current_ms')) is int
                 and gap['earliest_previous_ms'] < gap['latest_current_ms'] for gap in gaps),
                 'predecessor_gap_invalid')
        if latest-previous_interval['earliest_ms'] > MAX_GAP_MS:
            gaps.append(dict(earliest_previous_ms=previous_interval['earliest_ms'], latest_current_ms=latest))
        state = dict(account_id=account, uid_sha256=uid, baseline_time_ms=base_time,
            baseline_equity_usdt=str(base), processed_through_ms=latest,
            observation_interval=result['observation_interval'],
            cumulative_income_usdt=str(income), cumulative_net_transfer_usdt=str(transfers),
            wallet_balance_usdt=str(wallet), adjusted_equity_usdt=str(adjusted),
            high_water_adjusted_equity_usdt=str(peak), current_drawdown_ratio=str(drawdown),
            max_drawdown_ratio=str(maximum), known_breach=breach, unresolved_sampling_gaps=gaps,
            financial_evidence_verified=True, predecessor_id=prior['evaluation_id'],
            sample_id=raw['sample_id'], income_evidence_sha256=income_window['evidence_sha256'],
            policy_revision=policy['revision'], policy_receipt_sha256=policy['receipt_sha256'], evaluator_version=1)
        state['evaluation_id'] = _hash(state)
        result['state'] = state
        if gaps:
            result['reasons'].append('observation_sampling_gap')
        if breach:
            result['reasons'].append('known_drawdown_breach')
        attribution_ok = (isinstance(attribution, dict) and attribution.get('account_id') == account
            and attribution.get('uid_sha256') == uid and attribution.get('receipt_sha256') == policy['receipt_sha256']
            and attribution.get('ready') is True and not attribution.get('pending')
            and not attribution.get('rejected') and not attribution.get('reason')
            and _hex(attribution.get('evidence_sha256'))
            and type(attribution.get('coverage_start_ms')) is int
            and type(attribution.get('coverage_end_ms')) is int
            and attribution['coverage_start_ms'] == base_time and attribution['coverage_end_ms'] >= latest)
        if not attribution_ok:
            result['reasons'].append('attribution_unverified')
        if not result['reasons']:
            result['status'] = 'VERIFIED_CANDIDATE'
            result['current_eligible'] = result['observation_fresh']
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError) as exc:
        # Only local validators supply specific codes; never leak source payloads.
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).replace('_', '').isalnum() else 'candidate_input_invalid'
        result['state'] = None
        result['reasons'].append(reason)
    return result
