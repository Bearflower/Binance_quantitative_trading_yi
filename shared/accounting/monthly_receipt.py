"""Replay from the immutable month-close evidence, never from today's wallet."""
from decimal import Decimal, ROUND_DOWN, localcontext, ROUND_HALF_EVEN
import json
import re
from shared.live_portfolio import MAIN, four_live
from .allocation_provenance import (METHOD, amount, entries_digest, _strategy_entries,
                                    validate_allocation_chain)
from .monthly_math import approved_rule, digest, monthly

MODE = 'three_strategy_v1'
ACCOUNT = 'default'


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def applies(month, strategy):
    return month >= '2027-01' and strategy in MAIN and four_live()


def build(*args, **kwargs):
    with localcontext() as ctx:
        ctx.prec = 28
        ctx.rounding = ROUND_HALF_EVEN
        return _build(*args, **kwargs)


def _build(period, source, prior, policy, point, net, proof, approvals, reserve):
    rows, old = _strategy_entries(prior)
    closing = {k: str(amount(v['allocated_amount'])) for k,v in old.items()}
    first = period == '2027-01'
    check(first or set(old) == set(MAIN), 'wrong_parent')
    caps = policy.payload['allocation_ceilings_usdt']
    gross = min(amount(point['current_equity_usd']), amount(point['wallet_balance_usdt']))
    gross = gross.quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)
    check(Decimal('.15') <= reserve < 1, 'cash_reserve')
    pool = (gross*(1-reserve)).quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)
    metrics = {k: dict(realized=net[k], fees='0', funding='0', base=closing[k],
                       limit=str(caps[k]), allowed=True) for k in MAIN}
    # net already contains signed commissions and funding.
    data = dict(account=ACCOUNT, source_month=source, verified=True, gaps=0, frozen=False,
                closing=closing, metrics=metrics, gross=str(gross), distributable=str(pool))
    plan = monthly(period, data, None if first else dict(period=source, amounts=closing))
    result = []
    for sid in MAIN:
        floor = max(amount(closing[sid]), amount(old[sid].get('holdings_floor_usdt',0)))
        check(floor <= amount(caps[sid]), 'previous_floor_exceeds_cap')
        value = plan['amounts'][sid]
        result.append(dict(strategy_id=sid, strategy_name=old[sid].get('strategy_name',sid),
            allocated_amount=value, rank=plan['order'].index(sid)+1, initial_capital=closing[sid],
            realized_pnl=net[sid], return_rate=str(Decimal(net[sid])/amount(closing[sid])),
            allocated_ratio=str(amount(value)/pool), caliber='net_realized_including_fees_and_funding',
            holdings_floor_usdt=str(floor), previous_allocation_id=prior['id'],
            previous_entries_sha256=entries_digest(rows), publication_method=METHOD,
            allocation_constraint=MODE, history_acceptance_sha256=policy.receipt_sha256,
            plan_month=period, rule_sha256=digest(approved_rule()), income_sha256=proof,
            entry_policy_sha256=approvals[sid], risk_time_ms=point['as_of_ms'],
            retired_in_pool=plan['retired_in_pool'] if sid==MAIN[0] else '0',
            pool_usdt=plan['pool'], retained_usdt=plan['retained']))
    return gross, result


async def seal(conn, row, period, risk, net, proof, approvals, reserve):
    evidence = dict(period=period, account=ACCOUNT, allocation_id=row['id'],
                    entries_sha256=entries_digest(row['entries']), reserve=str(reserve),
                    point={k:risk[k] for k in ('current_equity_usd','wallet_balance_usdt','as_of_ms')},
                    net=net, proof=proof, approvals=approvals, rule=digest(approved_rule()),
                    acceptance=risk['acceptance_sha256'])
    await conn.execute("""INSERT INTO trading.monthly_settlement_receipt
        (account_id,period,allocation_id,evidence,fingerprint) VALUES($1,$2,$3,$4,$5)""",
        ACCOUNT,period,row['id'],json.dumps(evidence,allow_nan=False),digest(evidence))


async def verify(fetch, row, previous, approved, entries):
    period = entries[0]['plan_month']
    record = await fetch("""SELECT r.evidence,r.fingerprint,c.total_capital,c.status,
        c.strategy_count,c.is_first_month,c.entries AS actual,
        left(p.month::text,7) AS source,
        (SELECT count(*) FROM public.capital_allocation
         WHERE left(month::text,7)=$1) AS copies
        FROM trading.monthly_settlement_receipt r
        JOIN public.capital_allocation c ON c.id=r.allocation_id
        JOIN public.capital_allocation p ON p.id=$4
        WHERE r.period=$1 AND r.account_id=$2 AND c.id=$3
          AND left(c.month::text,7)=$1""",period,ACCOUNT,row['id'],previous['id'])
    check(record and record['copies']==1 and record['status']=='active'
          and record['strategy_count']==3 and record['is_first_month'] is False,
          'monthly_receipt_missing_or_ambiguous')
    ev = record['evidence']
    if isinstance(ev,str):
        ev = json.loads(ev)
    check(digest(ev)==record['fingerprint'] and ev['period']==period and ev['account']==ACCOUNT
          and ev['allocation_id']==row['id'] and ev['acceptance']==approved.receipt_sha256
          and ev['rule']==digest(approved_rule()) and set(ev['net'])==set(ev['approvals'])==set(MAIN)
          and all(re.fullmatch('[a-f0-9]{64}',v) for v in [ev['proof'],*ev['approvals'].values()]),
          'monthly_evidence_invalid')
    gross, expected = build(period, record['source'],previous,approved,ev['point'],ev['net'],
                            ev['proof'],ev['approvals'],amount(ev['reserve']))
    check(entries_digest(entries)==entries_digest(expected)==ev['entries_sha256']
          ==entries_digest(record['actual']) and amount(record['total_capital'])==gross,
          'monthly_replay_mismatch')
    spent=sum(amount(e['allocated_amount']) for e in entries)
    pool=amount(entries[0]['pool_usdt'])
    check(spent+amount(entries[0]['retained_usdt'])==pool<=gross*(1-amount(ev['reserve'])),
          'monthly_pool_mismatch')


def require_monthly_row(row, month, strategy):
    """Require the sealed top row; its pre-transition ancestors may be legacy."""
    check(row and strategy in MAIN,'monthly_missing')
    entries, by_owner = _strategy_entries(row)
    check(set(by_owner)==set(MAIN) and all(e.get('allocation_constraint')==MODE
          and e.get('plan_month')==month and e.get('publication_method')==METHOD for e in entries),
          'monthly_scope_mismatch')
    return by_owner


async def verified_amount(db, month, strategy):
    fetch = getattr(db,'fetch_one',None) or db.fetchrow
    row = await fetch("""SELECT id,entries FROM public.capital_allocation
        WHERE left(month::text,7)=$1 AND status='active' ORDER BY id DESC LIMIT 1""",month)
    by_owner = require_monthly_row(row, month, strategy)
    await validate_allocation_chain(db,row)
    return amount(by_owner[strategy]['allocated_amount'])
