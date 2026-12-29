"""Live permissions are narrower than the immutable historical accounting scope."""
from copy import deepcopy
from decimal import Decimal
import json
import os

MAIN = ('btc_eth', 'btc_eth_aggressive', 'new_coin')
LIVE = MAIN + ('grid',)
RETIRED = 'hrs'
PROFILE = 'four-v1'
VARIABLE = 'TRADING_PORTFOLIO'


def four_live():
    mode = os.environ.get(VARIABLE, 'legacy')
    if mode not in ('legacy', PROFILE):
        raise ValueError('unknown trading portfolio')
    return mode == PROFILE


def deny_retired_process():
    if four_live():
        raise RuntimeError('hrs_retired_from_live_portfolio')


def runtime_config(config):
    """Never mutate replay configuration, historical ownership or the signed ledger."""
    if not four_live():
        return config
    cfg = deepcopy(config)
    ids = [r['strategy_id'] for r in cfg['strategies']]
    if len(ids) != len(LIVE)+1 or set(ids) != {*LIVE, RETIRED}:
        raise ValueError('unexpected source strategy scope')
    cfg['strategies'] = [r for r in cfg['strategies'] if r['strategy_id'] in LIVE]
    trial = cfg['reduced_trial']
    for field in ('strategies', 'cohort_start_utc', 'cohort_ceiling_usdt'):
        if set(trial[field]) != {'btc_eth_aggressive', RETIRED} or len(trial[field]) != 2:
            raise ValueError('unexpected trial scope')
    trial['strategies'] = ['btc_eth_aggressive']
    for field in ('cohort_start_utc', 'cohort_ceiling_usdt'):
        trial[field].pop(RETIRED)
    mvp = cfg['purpose_driven_mvp']
    mvp['candidates'] = [s for s in mvp['candidates'] if s in LIVE]
    if mvp.get('selected_strategy') == RETIRED:
        raise ValueError('retired strategy selected for tuning')
    cfg.pop('snapshot_collection', None)
    allocation = cfg['capital_allocation']
    if sorted(allocation['participating_strategies']) != sorted((*MAIN, RETIRED)):
        raise ValueError('unexpected allocation scope')
    # Old rankings and fallback weights have no authority over the new cohort.
    allocation.update(enabled=False, mode='shadow_only', participating_strategies=list(MAIN),
                      rank_ratios=[], fallback={}, frozen_strategies=[RETIRED])
    return cfg


def frozen_summary(entries):
    """Accounting-only projection. No entry authorisation, redistribution or rounding."""
    if isinstance(entries, str):
        entries = json.loads(entries, parse_float=Decimal)
    if not isinstance(entries, list) or len(entries) != len(MAIN)+1:
        raise ValueError('invalid ledger length')
    values = {}
    for row in entries:
        sid = row['strategy_id']
        if sid not in (*MAIN, RETIRED) or sid in values:
            raise ValueError('invalid ledger scope')
        value = Decimal(str(row['allocated_amount']))
        if not value.is_finite() or value < 0 or value.as_tuple().exponent < -8 or value >= 10**12:
            raise ValueError('invalid ledger amount')
        values[sid] = value
    held = values.pop(RETIRED)
    return dict(main_allocations={k: str(values[k]) for k in MAIN},
                frozen_hrs_usdt=str(held), main_total_usdt=str(sum(values.values())),
                ledger_total_usdt=str(sum(values.values())+held), grid_account='separate')


def january_preview(source_month, entries):
    """One-off simulation only. The existing four amounts already include HRS."""
    if source_month != '2026-12':
        raise ValueError('unexpected transition month')
    ledger = frozen_summary(entries)
    amounts = [Decimal(ledger['main_allocations'][key]) for key in MAIN]
    amounts.append(Decimal(ledger['frozen_hrs_usdt']))
    # Bind the simulation to the reviewed closing amounts. Never reuse a
    # historical figure after a ledger change or publish a fallback plan.
    if amounts != list(map(Decimal, ('74.88930191','112.34110424','93.61162738','52.36'))):
        raise ValueError('closing amounts changed')
    units = [int(a * 100_000_000) for a in amounts]
    pool, basis = sum(units), sum(units[:-1])
    shares, remainders = zip(*(divmod(pool * weight, basis) for weight in units[:-1]))
    output = list(shares)
    order = sorted(range(len(MAIN)), key=lambda i: (-remainders[i], i))
    for i in order[:pool-sum(output)]:
        output[i] += 1
    def render(n):
        return f'{n//100_000_000}.{n%100_000_000:08d}'
    return dict(active=False, source_month=source_month, target_month='2027-01',
                assumption='proportional_to_december_main', grid_account='separate',
                included_hrs_usdt=render(units[-1]), total_usdt=render(pool),
                main_allocations=dict(zip(MAIN, map(render, output))))
