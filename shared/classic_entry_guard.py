"""four-v1 main account only. Historical acceptance never substitutes for a live point."""
import asyncio
from contextvars import ContextVar
from decimal import Decimal
import json
import time

from shared.accounting.history_tolerance import validate_history_acceptance
from shared.live_portfolio import four_live

# Take the newest point across revisions. Never filter out a failed
# latest point or a revoked receipt in favour of an earlier successful one.
LATEST = """
SELECT h.*, rp.sample_time_ms, rp.payload AS point, clock_timestamp() AS checked_at,
       EXISTS(SELECT 1 FROM trading.account_risk_breach b WHERE b.account_id=h.account_id) AS breached
FROM (SELECT account_id, revision, receipt_sha256, payload
      FROM trading.historical_risk_acceptance WHERE account_id=$1
      ORDER BY revision DESC LIMIT 1) h
JOIN LATERAL (
    SELECT latest.*, count(*) OVER () AS peers FROM (
        SELECT sample_time_ms, policy_revision, payload FROM trading.classic_account_risk_point
        WHERE account_id=h.account_id
        ORDER BY sample_time_ms DESC FETCH FIRST 1 ROW WITH TIES
    ) latest
) rp ON rp.policy_revision=h.revision AND rp.peers=1
JOIN trading.strategy_risk_active a ON a.account_id=h.account_id AND a.strategy_id=$2
JOIN trading.strategy_risk_policy p USING (strategy_id)
WHERE a.revision=$3 AND p.account_id=a.account_id AND p.revision=a.revision
  AND p.effective_at<=clock_timestamp() AND p.expires_at>clock_timestamp()
"""


def permits(row, account):
    if not row or row['breached'] is not False or account != 'default':
        return False
    at = row['checked_at']
    receipt = validate_history_acceptance(row, account, now=at)
    if receipt is None:
        return False
    point = row['point']
    if isinstance(point, str):
        point = json.loads(point)
    stamp = row['sample_time_ms']
    attr = point['income_attribution']
    observed = point['observation']
    return (
        point['account_id'] == account and point['account_mode'] == 'classic'
        and point['status'] == 'VERIFIED_WITH_ACCEPTED_HISTORY'
        and type(point['policy_revision']) is int and point['policy_revision'] == receipt.revision
        and point['acceptance_sha256'] == receipt.receipt_sha256
        and point['method'] == receipt.payload['classic_risk_method']
        and point['baseline']['uid_sha256'] == observed['uid_sha256'] == receipt.exchange_uid_sha256
        and point['financial_evidence_verified'] is True and point['known_breach'] is None
        and point['reasons'] == [] and not point.get('unresolved_sampling_gap_through_ms')
        and type(point['as_of_ms']) is int and point['as_of_ms'] == stamp
        and 0 <= int(at.timestamp()*1000)-stamp <= 120000
        and Decimal(str(point['limit_ratio'])) == receipt.risk_limit_ratio == Decimal('.05')
        and 0 <= Decimal(str(point['max_drawdown_ratio'])) < receipt.risk_limit_ratio
        and attr['ready'] is True and attr['status'] == 'VERIFIED'
        and attr['account_id'] == account and attr['receipt_sha256'] == receipt.receipt_sha256
        and attr['pending'] == [] and attr['rejected'] == []
        and type(attr['coverage_end_ms']) is int and 0 <= stamp-attr['coverage_end_ms'] <= 120000
    )


async def check_point(conn, account, strategy, revision):
    from shared.entry_risk_policy import EntryDenied
    try:
        row = await conn.fetchrow(LATEST, account, strategy, revision, timeout=2)
        if permits(row, account):
            return
    except Exception as exc:
        raise EntryDenied('classic_entry_evidence_unavailable') from exc
    raise EntryDenied('classic_entry_evidence_blocked')


# A capped strategy has no reduced-entry reservation. Carry the exact version
# seen during sizing only within this task, and consume it once before sending.
_checked = ContextVar('capped_sizing', default=None)


def remember(manager, revision, remaining=None, margin=None):
    _checked.set((manager, asyncio.current_task(), revision, time.monotonic(), remaining, margin)
                 if revision else None)


def bind_intent(manager, symbol, side, quantity, quote):
    if not four_live():
        return
    from shared.entry_risk_policy import EntryDenied, number
    ticket = _checked.get()
    _checked.set(None)
    if (not ticket or len(ticket) != 6 or ticket[0] is not manager
            or ticket[1] is not asyncio.current_task()):
        raise EntryDenied('missing_capped_entry_check')
    _checked.set((*ticket, symbol, side, number(quantity), number(quote)))


async def capped_order(manager, strategy, send, **params):
    if not four_live():
        return await send(**params)
    from shared.entry_risk_policy import EntryDenied, RiskPolicyStore, number
    from shared.order_submission_authorization import bind_submission_authorization
    ticket = _checked.get()
    _checked.set(None)
    if (not ticket or len(ticket) != 10 or ticket[0] is not manager
            or ticket[1] is not asyncio.current_task()
            or strategy not in ('btc_eth', 'new_coin') or manager.strategy_id != strategy):
        raise EntryDenied('missing_capped_entry_check')
    _, _, revision, checked, remaining, margin, symbol, side, qty, quote = ticket
    kind = params['order_type']
    if (params['symbol'] != symbol or params['side'] != side or kind not in ('LIMIT','MARKET')
            or number(params['quantity']) != qty or margin <= 0):
        raise EntryDenied('capped_order_intent_changed')

    async def authorize(wire):
        price = number(wire['price']) if kind == 'LIMIT' else quote
        if (wire['symbol'] != symbol or wire['side'] != side or wire['type'] != kind
                or number(wire['quantity']) > qty or margin * price > remaining * quote
                or (params.get('client_order_id') and wire.get('newClientOrderId') != params['client_order_id'])):
            raise EntryDenied('capped_wire_exceeds_check')
        try:
            policy = await asyncio.wait_for(RiskPolicyStore(manager.db).policy(strategy), 2)
        except asyncio.TimeoutError as exc:
            raise EntryDenied('capped_entry_check_timeout') from exc
        if (policy['mode'] != 'capped' or policy['revision'] != revision
                or not 0 <= time.monotonic()-checked <= 120):
            raise EntryDenied('capped_entry_check_changed')

    with bind_submission_authorization(authorize, include_params=True):
        return await send(**params)
