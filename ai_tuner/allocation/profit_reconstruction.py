"""Reviewed market-value bridge for advice, never a native PM equity anchor.

Capital/legacy ATH are carried as amounts, not scaled down by a mode-change
ratio. A private, read-only source bundle is explicitly pinned by deployment.
No exchange writes, database writes, risk overrides or missing-value defaults.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_CEILING, localcontext
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, parse_qs

METHOD = 'reviewed_pm_asset_reconstruction_v1'
BASIS = 'USDT_index_market_value_not_native_pm'
MAX_AGE_MS = 120000
QUANTUM = Decimal('.00000001')


class ReconstructionBlocked(ValueError):
    """The reviewed evidence does not support conservative profit advice."""


def require(condition, reason):
    if not condition:
        raise ReconstructionBlocked(reason)


def number(value):
    try:
        require(not isinstance(value, bool) and len(str(value)) <= 64, 'invalid_amount')
        n = Decimal(str(value))
        require(n.is_finite() and -18 <= n.as_tuple().exponent <= 18
                and len(n.as_tuple().digits) <= 40, 'invalid_amount')
        return n
    except (InvalidOperation, TypeError, ArithmeticError):
        raise ReconstructionBlocked('invalid_amount') from None


def validate_receipt(p, account, uid, cutover):
    try:
        require(isinstance(p, dict) and p['kind'] == METHOD, 'invalid_receipt_kind')
        require(p['account_id'] == account and p['exchange_uid_sha256'] == uid
                and re.fullmatch('[a-f0-9]{64}', uid) is not None, 'receipt_identity_mismatch')
        require(type(cutover) is int and type(p['cutover_ms']) is int
                and p['cutover_ms'] == cutover and type(p['snapshot_ms']) is int
                and p['snapshot_ms'] == cutover, 'receipt_cutover_mismatch')
        require(p['basis'] == BASIS and p['native_pm_equity_recovered'] is False
                and p['native_available_recovered'] is False, 'native_fields_must_stay_unknown')
        require(isinstance(p['approval_ref'], str) and p['approval_ref'].strip(), 'approval_missing')
        cash, sol = number(p['net_usdt']), number(p['net_sol'])
        require(cash > 0 and sol > 0, 'net_assets_invalid')
        c = p['price_candle']
        require(isinstance(c, list) and len(c) == 12 and type(c[0]) is int and type(c[6]) is int
                and c[0] % 60000 == 0 and c[6] == c[0]+59999
                and c[0] <= cutover <= c[6], 'price_time_invalid')
        op, hi, lo, close = map(number, c[1:5])
        require(0 < lo <= min(op, close) <= max(op, close) <= hi, 'price_range_invalid')
        require(type(p['classic_flat_ms']) is int and cutover <= p['classic_flat_ms'] <= cutover+3600000
                and number(p['classic_open_usdt']) == cash, 'classic_open_bridge_invalid')
        s = p['scope_review']
        require(all(s[k] is True for k in ('debt_free','positions_flat_at_boundary','no_unrecorded_assets'))
                and number(s['cutover_to_flat_income_usdt']) == 0
                and s['removed_from_trading_scope'] == [dict(asset='SOL',quantity=p['net_sol'])]
                and isinstance(s['legacy_measurement_uncertainty'], str)
                and bool(s['legacy_measurement_uncertainty'].strip()), 'asset_scope_unverified')
        require(set(p['evidence']) == {'support','index','flat','bridge'}, 'evidence_scope_invalid')
        for e in p['evidence'].values():
            name = e['path']
            require(isinstance(name,str) and name not in ('','.','..') and Path(name).name == name
                    and '/' not in name and '\\' not in name
                    and re.fullmatch('[a-f0-9]{64}', e['sha256']) is not None, 'evidence_reference_invalid')
        return p
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ReconstructionBlocked('receipt_fields_invalid') from None


def _read_pinned(path, sha):
    require(isinstance(sha,str) and re.fullmatch('[a-f0-9]{64}',sha) is not None, 'evidence_hash_pin_missing')
    require(not path.is_symlink() and path.is_file() and path.stat().st_size <= 8*1024*1024,
            'evidence_file_invalid')
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == sha, 'evidence_hash_mismatch')
    return raw


def verify_originals(p, documents):
    """Hashes pin originals; field comparisons pin what the receipt claims."""
    try:
        support, index, flat, bridge = (json.loads(documents[k]) for k in ('support','index','flat','bridge'))
        quantities = support['net_quantities']
        require(number(quantities['USDT']) == number(p['net_usdt'])
                and number(quantities['SOL']) == number(p['net_sol'])
                and support['timezone_confirmed'] is True
                and support['reported_snapshot_ms_at_second_start'] == p['snapshot_ms']
                and '没有任何负债' in support['net_asset_confirmation']['verbatim'], 'support_source_mismatch')
        require(index['response'] == [p['price_candle']], 'index_source_mismatch')
        url = urlsplit(index['source']);params = parse_qs(url.query)
        require(url.scheme == 'https' and url.netloc == 'fapi.binance.com'
                and url.path == '/fapi/v1/indexPriceKlines'
                and params == dict(pair=['SOLUSDT'],interval=['1m'],startTime=[str(p['price_candle'][0])],
                                  endTime=[str(p['price_candle'][6])],limit=['1']), 'index_origin_mismatch')
        q = flat['queries'];a = q['classic_account']['data']
        require(q['uid']['data'] == p['exchange_uid_sha256'] and flat['end_ms'] == p['classic_flat_ms']
                and all(q[k]['data'] == [] for k in ('classic_position','classic_orders','classic_algos'))
                and number(a['totalWalletBalance']) == number(p['classic_open_usdt'])
                and number(a['totalMarginBalance']) == number(p['classic_open_usdt'])
                and number(a['totalUnrealizedProfit']) == 0, 'flat_source_mismatch')
        require(bridge['account_id'] == p['account_id'] and bridge['uid_sha256'] == p['exchange_uid_sha256']
                and bridge['cutover_ms'] == p['cutover_ms'] and bridge['classic_flat_ms'] == p['classic_flat_ms']
                and bridge['positions_flat_at_boundary'] is True
                and bridge['post_cutover_fills_before_classic_flat'] == []
                and bridge['post_cutover_economic_income_before_classic_flat'] == []
                and bridge['income_report']['account_id'] == p['account_id']
                and bridge['income_report']['start_ms'] == p['cutover_ms']
                and bridge['income_report']['end_ms'] == p['classic_flat_ms']
                and bridge['income_report']['income_count'] == 0
                and number(bridge['income_report']['account_usdt_total']) == 0
                and bridge['income_report']['id_match_and_coverage_complete'] is True
                and not bridge['income_report']['coverage_gaps']
                and not bridge['income_report']['missing_income_fills']
                and not bridge['income_report']['attribution_conflicts']
                and bridge['income_report']['unattributed_count'] == 0, 'bridge_scope_mismatch')
        pre = bridge['preclose_pm_snapshot']
        require(pre['uid_hash'] == p['exchange_uid_sha256'] and pre['mode'] == 'pm'
                and pre['end_ms'] < p['cutover_ms'] and pre['cm'] == [] and pre['liabilities'] == [],
                'preclose_scope_invalid')
        wallets = {r['asset']:r for r in pre['nonzero_pm_wallets']}
        require(set(wallets) == {'USDT','SOL'} and number(wallets['SOL']['totalWalletBalance']) == number(p['net_sol']),
                'preclose_asset_scope_invalid')
        net_close = Decimal(0)
        for pos in pre['um']:
            symbol = pos['symbol'];qty = number(pos['positionAmt'])
            fills = q['classic_fills_'+symbol]['data']
            order = q['close_order_'+symbol]['data']
            require(order['status'] == 'FILLED' and order['reduceOnly'] is True
                    and order['positionSide'] == 'BOTH' and order['symbol'] == symbol,
                    'closing_order_invalid')
            remaining = qty
            for fill in fills:
                require(fill['orderId'] == order['orderId'] and fill['symbol'] == symbol
                        and fill['positionSide'] == 'BOTH' and fill['commissionAsset'] == 'USDT'
                        and pre['end_ms'] < fill['time'] < p['cutover_ms']
                        and fill['side'] in ('BUY','SELL'), 'closing_fill_invalid')
                remaining += number(fill['qty'])*(1 if fill['side'] == 'BUY' else -1)
                net_close += number(fill['realizedPnl'])-number(fill['commission'])
            require(remaining == 0, 'closing_quantity_unreconciled')
        require(number(wallets['USDT']['totalWalletBalance'])+net_close == number(p['net_usdt']),
                'closing_cash_unreconciled')
        transfer = bridge['sol_transfer']
        require(transfer['uid_sha256'] == p['exchange_uid_sha256']
                and transfer['method'] == 'GET' and transfer['endpoint'] == '/sapi/v1/asset/transfer'
                and transfer['type'] == 'MARGIN_CMFUTURE'
                and transfer['result']['total'] == 1 and len(transfer['result']['rows']) == 1,
                'sol_transfer_source_invalid')
        t = transfer['result']['rows'][0]
        require(t['asset'] == 'SOL' and t['status'] == 'CONFIRMED' and t['type'] == 'MARGIN_CMFUTURE'
                and number(t['amount']) == number(p['net_sol']) and type(t['tranId']) is int
                and p['cutover_ms'] <= t['timestamp'] <= p['classic_flat_ms'], 'sol_transfer_scope_mismatch')
    except (KeyError,TypeError,ValueError) as exc:
        if isinstance(exc, ReconstructionBlocked):raise
        raise ReconstructionBlocked('original_source_invalid') from None


def load_receipt(path, sha, account, uid, cutover):
    try:
        path = Path(path)
        p = json.loads(_read_pinned(path, sha))
        validate_receipt(p, account, uid, cutover)
        documents = {k:_read_pinned(path.parent/e['path'],e['sha256']) for k,e in p['evidence'].items()}
        verify_originals(p,documents)
        return p
    except (OSError, ValueError) as exc:
        if isinstance(exc, ReconstructionBlocked):
            raise
        raise ReconstructionBlocked('receipt_unreadable') from None


def assess(p, risk, *, principal, legacy_peak, prior_peak, now_ms, live_equity,
           available, ratio, minimum, live_wallet=None, live_unrealized=None):
    """Interval market-value bridge; immutable risk reasons remain disclosed.

    Reuse the already collected native cashflow/ownership observation. Sampling
    exceptions do not certify a historical PM quote; no native field is inferred.
    Current asset scope, conservation, identity and freshness remain mandatory.
    """
    try:
        with localcontext() as ctx:
            ctx.prec = 60
            require(risk['account_id'] == p['account_id'] and risk['financial_evidence_verified'] is True
                    and risk['method'] == 'classic_fixed_capital_cashflow_adjusted_drawdown_v1', 'current_financial_evidence_missing')
            at = risk['as_of_ms'];o = risk['observation'];a = risk['income_attribution']
            require(type(now_ms) is int and type(at) is int and 0 <= now_ms-at <= MAX_AGE_MS
                    and o['as_of_ms'] == at and type(o['observed_at_ms']) is int
                    and 0 <= o['observed_at_ms']-at <= MAX_AGE_MS, 'current_evidence_stale')
            base = number(p['classic_open_usdt'])
            require(risk['baseline'] == dict(exchange_time_ms=p['classic_flat_ms'],equity_usd=str(base),
                    uid_sha256=p['exchange_uid_sha256']), 'current_baseline_mismatch')
            require(o['uid_sha256'] == p['exchange_uid_sha256'] and o['single_asset_usdt'] is True
                    and o['coverage_complete'] is True and o['coverage_start_ms'] == p['classic_flat_ms']
                    and o['coverage_end_ms'] == at and o['native_source'] == 'signed:GET /fapi/v1/income',
                    'current_scope_or_coverage_invalid')
            require(a['ready'] is True and a['account_id'] == p['account_id']
                    and a['receipt_sha256'] == risk['acceptance_sha256']
                    and type(a['coverage_end_ms']) is int and 0 <= at-a['coverage_end_ms'] <= MAX_AGE_MS,
                    'current_attribution_unverified')
            income, flows = number(o['cumulative_income_usdt']), number(o['cumulative_net_transfer_usdt'])
            wallet, equity = number(o['wallet_balance_usdt']), number(o['margin_balance_usdt'])
            require(wallet == base+income+flows and equity == wallet+number(o['unrealized_pnl_usdt'])
                    and wallet == number(live_wallet)
                    and number(live_equity) == number(live_wallet)+number(live_unrealized),
                    'current_conservation_or_snapshot_race')
            principal, legacy_peak, prior_peak = map(number,(principal,legacy_peak,prior_peak))
            avail, ratio, minimum = map(number,(available,ratio,minimum))
            require(principal > 0 and min(legacy_peak,prior_peak,avail) >= 0 and 0 < ratio <= 1 and minimum > 0,
                    'profit_config_invalid')
            cash, qty = number(p['net_usdt']), number(p['net_sol'])
            initial_low = (cash+qty*number(p['price_candle'][3])).quantize(QUANTUM,rounding=ROUND_FLOOR)
            initial_high = (cash+qty*number(p['price_candle'][2])).quantize(QUANTUM,rounding=ROUND_CEILING)
            delta = min(equity,number(live_equity))-base-flows
            upper_delta = max(equity,number(live_equity))-base-flows
            low, high = initial_low+delta, initial_high+upper_delta
            known_peak = number(risk['prior_high_water_adjusted_equity_usdt'])
            require(known_peak >= base, 'historical_peak_invalid')
            observed_threshold = initial_high+known_peak-base
            threshold = max(principal,legacy_peak,initial_high,prior_peak,observed_threshold)
            profit = max(Decimal(0), min(low-principal, income))
            remaining_profit = max(Decimal(0),profit+min(flows,Decimal(0)))
            suggestion = min(remaining_profit*ratio,avail).quantize(QUANTUM,rounding=ROUND_FLOOR)
            reason = ('not_new_high' if high <= threshold else
                      'uncertainty_crosses_peak' if low <= threshold else
                      'not_profitable' if profit <= 0 else
                      'below_min_extract' if suggestion < minimum else 'eligible')
            return dict(method=METHOD,basis=BASIS,initial_low=initial_low,initial_high=initial_high,
                current_low=low,current_high=high,principal=principal,legacy_peak=legacy_peak,
                prior_peak=prior_peak,threshold=threshold,classic_pnl=delta,realized_net_income=income,
                net_transfers=flows,conservative_profit=profit,suggestion=suggestion,reason=reason,
                capital_deficit=max(Decimal(0),principal-low),peak_deficit=max(Decimal(0),threshold-low),
                risk_reasons=list(risk.get('reasons',[])),as_of_ms=at)
    except (KeyError,TypeError,IndexError):
        raise ReconstructionBlocked('current_observation_invalid') from None
