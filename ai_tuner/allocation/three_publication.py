"""Opt-in main-account settlement. No exchange client or legacy publisher."""
import asyncio
from datetime import timedelta
from decimal import Decimal
import json
import os

from shared.live_portfolio import MAIN, four_live
from shared.accounting.allocation_provenance import METHOD, amount, entries_digest, validate_allocation_chain
from shared.accounting.history_tolerance import read_history_acceptance
from shared.accounting.income_integrity import require_income_integrity
from shared.accounting.report_reader import read_monthly_economic_report
from ai_tuner.monitor import sampler
from ai_tuner.monitor.classic_account_risk import risk_allows_allocation
from .classic_publication import CST, _attribution_ready, _entries, risk_policy_digest
from shared.accounting.monthly_math import approved_rule, digest
from shared.accounting.monthly_receipt import build, seal

MODE = 'three_strategy_v1'
ACCOUNT = 'default'


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


class Window:
    """Bound fetches before materializing a report. Never count a truncated page."""
    def __init__(self, conn):
        self.conn = conn
        self.remaining = 25000
        self.scope = {}

    async def fetch_report_cursors(self, sql, account, start, end):
        # Only group valid coverage by the exact dimensions used by
        # coverage_watermark. Double the integer endpoints so the
        # discrete successor used by int8range cannot bridge a one-ms gap.
        # [a,b] becomes [2a,2b+1), decoded by positive integer division.
        from shared.accounting.report_reader import _CURSOR_SQL
        from shared.accounting.account_cutover import account_cutover_ms
        cutover = account_cutover_ms(account)
        check(sql == _CURSOR_SQL and account == ACCOUNT, 'unexpected_cursor_scope')
        if cutover is None or start < cutover:
            return await self.fetch_all(sql, account, start, end)
        # Only the exact union of the two inputs to observed_symbol_windows
        # can narrow the fill scope. Never filter account-wide income coverage.
        symbols = None
        if set(self.scope) == {'income', 'fills'}:
            symbols = sorted(self.scope['income'] | self.scope['fills'])
        query = f"""SELECT account_id,source,income_type,symbol,
            lower(span)/2 AS window_start_ms, (upper(span)-1)/2 AS covered_until_ms,
            TRUE AS page_complete, 'ok'::text AS request_status
            FROM (SELECT account_id,source,income_type,symbol,
                  range_agg(int8range(2*window_start_ms::bigint,2*covered_until_ms::bigint,'[]')) AS spans
                  FROM ({sql}) raw
                  WHERE page_complete IS TRUE AND request_status='ok'
                    AND ($4::text[] IS NULL OR symbol IS NULL OR symbol=ANY($4::text[]))
                  GROUP BY account_id,source,income_type,symbol) grouped
            CROSS JOIN LATERAL unnest(spans) AS ranges(span)"""
        return await self.fetch_all(query, account, start, end, symbols)

    async def fetch_all(self, sql, *args):
        rows = await self.conn.fetch(sql + f' LIMIT {self.remaining + 1}', *args)
        self.remaining -= len(rows)
        check(self.remaining >= 0, 'monthly_window_too_large')
        from shared.accounting.report_reader import _INCOME_SQL, _FILL_SQL
        if sql in (_INCOME_SQL, _FILL_SQL):
            self.scope['income' if sql == _INCOME_SQL else 'fills'] = {
                r['symbol'] for r in rows if r['symbol']}
        return rows


async def income(conn, start, end):
    report = await read_monthly_economic_report(Window(conn), ACCOUNT, start, end,
        include_reviewed_overrides=True, include_derived_attribution=True)
    check(report['strategy_attribution_complete'] is True
          and report['id_match_and_coverage_complete'] is True
          and not report['other_asset_totals']
          and set(report['by_strategy']) <= {*MAIN, 'hrs'}
          and report['income_count'] == len(report['events'])
          and (report['start_ms'], report['end_ms']) == (start, end),
          'monthly_attribution_incomplete')
    net = {sid: Decimal(item['net_usdt']) for sid, item in report['by_strategy'].items()}
    check(sum(net.values()) == Decimal(report['account_usdt_total']), 'income_mismatch')
    return {sid: format(net.get(sid, Decimal(0)), 'f') for sid in MAIN}, digest(report['events'])


# Separate, one-period authority. No effect on trading or the history ledger.
JANUARY = {
    "period": "2027-01",
    "account": "default",
    "revision": 8,
    "history": "3cc7ce0f98023a68a4abaa45dfb2ce79b67a46366e6463c2cb10388f657e027a",
    "policies": {
        "btc_eth": "760fb74821b80a86fa2c18baa4791dd37e306599898b7d37d02747668114d2cb",
        "btc_eth_aggressive": "dbba42b47cd8ec241360dc8109c4d8099ce84a572b43b6595a67129dbc68f0bb",
        "new_coin": "3e1ccff8199a0c85aa79558cdadf19da3eb96bd8251c3b61f59c117277b026f9"
    },
    "approved": "2026-12-27",
    "retired_in_pool": "52.36"
}
JANUARY_PIN = 'fea6f138f2d5be5d0759d1412c4b6a868d780ba97d6732b76b3e8b5b5542420a'


def january_permitted(policy, period, proofs):
    return (digest(JANUARY) == JANUARY_PIN and period == JANUARY['period']
            and policy.account_id == JANUARY['account'] and policy.automatic_allocation is True
            and policy.revision == JANUARY['revision']
            and policy.receipt_sha256 == JANUARY['history']
            and proofs == JANUARY['policies'])


FEBRUARY = '2027-02'
FEBRUARY_ENV = 'FEBRUARY_SETTLEMENT_PIN'


def settlement_scope(period):
    january = os.getenv('JANUARY_SETTLEMENT_PIN')
    february = os.getenv(FEBRUARY_ENV)
    if january is not None:
        check(february is None and period == '2027-01' and january == JANUARY_PIN,
              'outside_approved_january')
    if period == FEBRUARY or february is not None:
        check(period == FEBRUARY and february and len(february) == 64
              and all(c in '0123456789abcdef' for c in february), 'outside_approved_february')
    return january, february


async def _february_manifest(conn, policy):
    """Derive the review candidate only. This function never grants permission."""
    check(policy and policy.account_id == ACCOUNT and policy.automatic_allocation is True
          and policy.revision == JANUARY['revision']
          and policy.receipt_sha256 == JANUARY['history'], 'february_history_changed')
    proofs = {}
    for sid in sorted(MAIN):
        previous = await conn.fetchrow("""SELECT * FROM trading.strategy_risk_policy
            WHERE account_id=$1 AND strategy_id=$2 AND revision=6""", ACCOUNT, sid)
        check(previous and risk_policy_digest(previous) == JANUARY['policies'][sid],
              'february_predecessor_changed')
        row = await conn.fetchrow(ACTIVE_POLICY, ACCOUNT, sid)
        check(row and row['account_id'] == ACCOUNT and row['strategy_id'] == sid
              and row['revision'] == 7 and row['freeze_allocation'] is True
              and row['allow_add'] is False and row['mode'] in ('reduced', 'capped')
              and all(row[k] == previous[k] for k in ('mode', 'multiplier', 'ratio_cap', 'entry_ceiling'))
              and amount(row['entry_ceiling']) <= amount(policy.payload['entry_risk_ceilings_usdt'][sid])
              and row['effective_at'] > previous['effective_at']
              and row['expires_at'] > row['effective_at']
              and row['expires_at'] - row['effective_at'] <= timedelta(days=31),
              'february_policy_changed')
        proofs[sid] = risk_policy_digest(row)
    return dict(period=FEBRUARY, account=ACCOUNT, method=MODE, history=policy.receipt_sha256,
                history_revision=policy.revision, revision=7, policies=proofs,
                rule=digest(approved_rule()), retired_in_pool='0')


async def preview_february(conn):
    """Read a consistent snapshot and return a draft for independent approval."""
    async with conn.transaction(isolation='repeatable_read', readonly=True):
        policy = await read_history_acceptance(conn, ACCOUNT, now=await clock(conn))
        manifest = await _february_manifest(conn, policy)
        return dict(status='DRAFT_NOT_AUTHORIZED', manifest=manifest, candidate_sha256=digest(manifest))


ACTIVE_POLICY = """SELECT p.* FROM trading.strategy_risk_policy p
    JOIN trading.strategy_risk_active a USING(account_id,strategy_id,revision)
    WHERE p.account_id=$1 AND p.strategy_id=$2 AND p.effective_at <= clock_timestamp()
    AND p.expires_at > clock_timestamp()"""


async def authorize(conn, policy, period=None):
    pin, february = settlement_scope(period)
    from scripts.ops.four_strategy import INVENTORY
    retired = await conn.fetchrow(INVENTORY, ACCOUNT)
    check(retired and all(retired[key]==0 for key in
          ('positions','claims','reservations','entry_permissions')), 'hrs_still_active')
    caps = policy.payload['allocation_ceilings_usdt']
    entry = policy.payload['entry_risk_ceilings_usdt']
    check(set(caps) == {*MAIN, 'hrs'} == set(entry), 'approval_scope')
    if february is not None:
        manifest = await _february_manifest(conn, policy)
        check(digest(manifest) == february, 'february_pin_mismatch')
        return manifest['policies']
    proofs = {}
    for sid in sorted(MAIN):
        row = await conn.fetchrow(ACTIVE_POLICY, ACCOUNT, sid)
        check(row and row['mode'] in ('reduced','capped') and row['allow_add'] is False
              and amount(row['entry_ceiling']) <= amount(entry[sid]), 'entry_policy_invalid')
        proofs[sid] = risk_policy_digest(row)
        if pin is not None:
            check(row['revision'] == 6 and row['freeze_allocation'] is True, 'january_policy_changed')
        elif row['freeze_allocation'] is not False:
            check(row['revision'] != 7, 'revision_seven_requires_february_scope')
            override = policy.payload.get('allocation_freeze_overrides', {}).get(sid, {})
            check(row['freeze_allocation'] is True and override.get('revision') == row['revision']
                  and override.get('policy_sha256') == proofs[sid], 'unapproved_freeze')
    if pin is not None:
        check(pin == JANUARY_PIN and january_permitted(policy, period, proofs), 'unapproved_freeze')
    return proofs


async def clock(conn):
    return await conn.fetchval('SELECT clock_timestamp()')


async def settle(conn, jobs, risk):
    # Never queue ahead of the sampler. Use the existing writer lock namespaces.
    await conn.execute("SET LOCAL lock_timeout='250ms'")
    for key,seed in [('classic-account-risk-v1:default',0),(ACCOUNT,7183),
                     ('income-integrity-v1:default',0)]:
        check(await conn.fetchval('SELECT pg_try_advisory_xact_lock(hashtextextended($1,$2))',
                                  key,seed), 'writer_busy')
    now = await clock(conn)
    local = now.astimezone(CST)
    right = local.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    period = right.strftime('%Y-%m')
    left = (right-timedelta(days=1)).replace(day=1)
    source = left.strftime('%Y-%m')
    check(local.day <= 3 and period >= '2027-01', 'outside_settlement_window')
    settlement_scope(period)
    existing = await conn.fetch("SELECT id,entries,status FROM public.capital_allocation "
        "WHERE left(month::text,7)=$1 LIMIT 2",period)
    policy = await read_history_acceptance(conn,ACCOUNT,now=now)
    check(policy and policy.automatic_allocation is True, 'allocation_not_authorized')
    check(risk_allows_allocation(risk,policy,int(now.timestamp()*1000)), 'risk_not_ready')
    if existing:
        check(len(existing)==1 and existing[0]['status']=='active'
              and set(_entries(existing[0]['entries'])[1])==set(MAIN)
              and all(e.get('allocation_constraint')==MODE for e in _entries(existing[0]['entries'])[0]),
              'conflicting_month')
        await validate_allocation_chain(conn,existing[0],policy=policy)
        return 'already_recorded'
    parents = await conn.fetch("SELECT id,entries FROM public.capital_allocation "
        "WHERE left(month::text,7)=$1 AND status='active' LIMIT 2",source)
    check(len(parents)==1, 'missing_or_ambiguous_parent')
    prior = parents[0]
    await validate_allocation_chain(conn,prior,policy=policy)
    await require_income_integrity(conn,ACCOUNT)
    # Keep the full month in one bounded, serial statement. No global changes.
    await conn.execute("SET LOCAL jit=off; SET LOCAL work_mem='24MB'; "
                       "SET LOCAL max_parallel_workers_per_gather=0")
    net, proof = await income(conn,int(left.timestamp()*1000),int(right.timestamp()*1000))
    approvals = await authorize(conn,policy,period)
    gross, entries = build(period,source,prior,policy,risk,net,proof,approvals,
                           amount(jobs.config['capital_allocation']['reserve_ratio']))
    kind = await conn.fetchval("""SELECT data_type FROM information_schema.columns
        WHERE table_schema='public' AND table_name='capital_allocation' AND column_name='month'""")
    check(kind in ('date','character varying','text'), 'month_schema')
    month = right.date() if kind=='date' else period
    inserted = await conn.fetchrow("""INSERT INTO public.capital_allocation
        (month,total_capital,strategy_count,is_first_month,entries,status,created_at)
        VALUES ($1,$2,3,false,$3,'active',clock_timestamp()) RETURNING id,entries""",
        month,gross,json.dumps(entries,sort_keys=True,allow_nan=False))
    await seal(conn, inserted, period, risk, net, proof, approvals,
               amount(jobs.config['capital_allocation']['reserve_ratio']))
    await validate_allocation_chain(conn,inserted,policy=policy)
    check(entries_digest(inserted['entries'])==entries_digest(entries),'write_mismatch')
    live_parent = await conn.fetch("SELECT id,entries FROM public.capital_allocation "
        "WHERE left(month::text,7)=$1 AND status='active' LIMIT 2",source)
    check(len(live_parent)==1 and live_parent[0]==prior, 'prior_changed')
    await require_income_integrity(conn,ACCOUNT)
    # Recheck the independent writer, current approval and month before committing.
    latest = await jobs.risk_for_consumer()
    current = await clock(conn)
    renewed = await read_history_acceptance(conn,ACCOUNT,now=current)
    check(renewed and renewed.receipt_sha256==policy.receipt_sha256 and latest==risk
          and risk_allows_allocation(latest,renewed,int(current.timestamp()*1000))
          and _attribution_ready(latest) and current.astimezone(CST).date()==local.date()
          and await authorize(conn,renewed,period)==approvals, 'final_recheck_failed')
    return 'published'


async def publish(jobs):
    check(four_live() and sampler.external() and jobs.budget['account_id']==ACCOUNT
          and os.getenv('TRADE_ACCOUNT_ID','default')==ACCOUNT
          and os.getenv('THREE_STRATEGY_PUBLICATION')==MODE, 'publication_disabled')
    risk = await jobs.risk_for_consumer()
    check(risk.get('financial_evidence_verified') is True and _attribution_ready(risk)
          and risk['known_breach'] in (None,False) and not any(risk['income_attribution'].get(k)
          for k in ('pending','rejected','reason')), 'independent_risk_unavailable')
    async def attempt():
        async with jobs.db.pool.acquire() as conn:
            async with conn.transaction(isolation='read_committed'):
                return await settle(conn,jobs,risk)
    return await asyncio.wait_for(attempt(),4)
