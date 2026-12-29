#!/usr/bin/env python3
"""Deterministic January 2027 three-strategy settlement simulation.

Reads reviewed snapshots (history acceptance payload, active 2026-12 allocation,
and current classic risk point) and runs the same pure build/pin checks used by
three_publication.settle. It never writes the database.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from shared.accounting.allocation_provenance import amount, entries_digest
from shared.accounting.history_tolerance import acceptance_digest, validate_history_acceptance
from shared.accounting.monthly_receipt import MODE, build
from shared.live_portfolio import MAIN
from ai_tuner.allocation import three_publication as tp
from ai_tuner.monitor.classic_account_risk import risk_allows_allocation


def simulate(policy_payload: dict, prior: dict, risk: dict, *,
             net: dict | None = None, proof: str = '0' * 64,
             reserve: str = '0.15') -> dict:
    os.environ.setdefault('TRADING_PORTFOLIO', 'four-v1')
    os.environ.setdefault('TRADE_ACCOUNT_ID', 'default')
    os.environ.setdefault('BINANCE_CLASSIC_CUTOVER_MS', str(policy_payload['classic_cutover_ms']))
    row = dict(account_id=policy_payload['account_id'], revision=policy_payload['revision'],
               payload=policy_payload, receipt_sha256=acceptance_digest(policy_payload))
    policy = validate_history_acceptance(row, 'default')
    if not tp.january_permitted(policy, tp.JANUARY['period'], tp.JANUARY['policies']):
        raise ValueError('january_pin_or_policy_mismatch')
    net = net or {sid: '0' for sid in MAIN}
    # 风控闸门：与 three_publication.settle 第168行一致。risk 必须处于 READY 且新鲜，
    # 否则一月结算只是模拟，不能输出 SIMULATION_OK 误导为「可执行」。
    # as_of_ms 缺失/非 int 或闸门 False 时直接 raise，不进入 build。
    if not isinstance(risk, dict) or type(risk.get('as_of_ms')) is not int:
        raise ValueError('risk_not_ready')
    now_ms = int(risk['as_of_ms'])
    if not risk_allows_allocation(risk, policy, now_ms):
        raise ValueError('risk_not_ready')
    gross, entries = build('2027-01', '2026-12', prior, policy, risk,
                           net, proof, tp.JANUARY['policies'], Decimal(reserve))
    if len(entries) != 3 or {e['strategy_id'] for e in entries} != set(MAIN):
        raise ValueError('january_entry_scope_invalid')
    if any(e.get('allocation_constraint') != MODE for e in entries):
        raise ValueError('january_constraint_invalid')
    pool = amount(entries[0]['pool_usdt'])
    spent = sum(amount(e['allocated_amount']) for e in entries)
    retained = amount(entries[0]['retained_usdt'])
    if spent + retained != pool or pool > gross * (1 - Decimal(reserve)):
        raise ValueError('january_pool_invariant_failed')
    if amount(entries[0]['retired_in_pool']) != Decimal(tp.JANUARY['retired_in_pool']):
        raise ValueError('january_hrs_pool_not_reallocated')
    return dict(status='SIMULATION_OK', period='2027-01', source='2026-12',
                policy_revision=policy.revision, policy_receipt=policy.receipt_sha256,
                pin=tp.JANUARY_PIN, gross=str(gross), pool=str(pool),
                spent=str(spent), retained=str(retained),
                retired_in_pool=entries[0]['retired_in_pool'],
                entries=[{k: e[k] for k in ('strategy_id', 'allocated_amount',
                                             'initial_capital', 'retired_in_pool',
                                             'allocation_constraint')} for e in entries],
                entries_digest=entries_digest(entries),
                risk_status=risk.get('status'), risk_reasons=risk.get('reasons'),
                risk_allowed=True,
                simulation_only=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--prior', type=Path, required=True)
    parser.add_argument('--risk', type=Path, required=True)
    parser.add_argument('--net', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = simulate(json.loads(args.policy.read_text()), json.loads(args.prior.read_text()),
                      json.loads(args.risk.read_text()),
                      net=json.loads(args.net.read_text()) if args.net else None)
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(text + '\n')
    print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
