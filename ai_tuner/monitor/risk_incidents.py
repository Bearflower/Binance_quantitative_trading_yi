"""Durable notification incidents; financial state is never softened here."""
from copy import deepcopy

HEALTHY = frozenset(('VERIFIED', 'VERIFIED_WITH_ACCEPTED_HISTORY'))
TRANSIENT_ATTRIBUTION = frozenset(('classic_native_watermark_stale', 'post_cutoff_fill'))
FAILURE_DELAY_MS = 120000  # three minute-spaced observations
RECOVERY_DELAY_MS = 60000  # two minute-spaced healthy observations
DATA_ALERT_COOLDOWN_MS = 3600000


def transient_failure(summary):
    if summary.get('status') != 'BLOCKED_DATA' or summary.get('known_breach'):
        return False
    reasons = summary.get('reasons', [])
    if reasons == ['current_income_attribution_pending']:
        attribution = summary.get('income_attribution') or {}
        pending = attribution.get('pending', [])
        if any(not isinstance(r, str) for r in pending):
            return False
        details = set(pending)
        if attribution.get('reason'):
            details.add(attribution['reason'])
        return bool(details) and details <= TRANSIENT_ATTRIBUTION
    if reasons in (['classic_risk_collection_failed:TimeoutError'],
                   ['classic_risk_collection_failed:ConnectionError']):
        return True
    return (reasons == ['classic_risk_collection_failed:BinanceAPIError']
            and summary.get('collection_error_code') in (-1001, -1003, -1006, -1007, -1021))


def advance(previous, summary, signature, now_ms):
    """Return checkpoint and optional event; only delivered() acknowledges sends."""
    state = deepcopy(previous)
    state['version'] = 1
    if summary.get('status') in HEALTHY and not summary.get('known_breach'):
        state.update(failure_count=0, first_failure_ms=None)
        first = state.get('first_healthy_ms')
        if first is None or now_ms < first:
            state.update(first_healthy_ms=now_ms, healthy_count=0)
        state['healthy_count'] = state.get('healthy_count', 0) + 1
        if (state.get('active_alert') and state['healthy_count'] >= 2
                and now_ms-state['first_healthy_ms'] >= RECOVERY_DELAY_MS):
            return state, 'recovery'
        return state, None
    state.update(healthy_count=0, first_healthy_ms=None)
    first = state.get('first_failure_ms')
    if first is None or now_ms < first:
        state.update(first_failure_ms=now_ms, failure_count=0)
    state['failure_count'] = state.get('failure_count', 0) + 1
    transient = transient_failure(summary)
    state['transient'] = transient
    if not transient:
        if (not state.get('active_alert') or state.get('alert_signature') != signature
                or state.get('alert_transient') is True):
            return state, 'fault'
    elif not state.get('active_alert'):
        last = state.get('last_data_alert_ms')
        # Clock rollback cannot postpone an alert indefinitely.
        if last is not None and last > now_ms:
            state['last_data_alert_ms'] = last = now_ms
        if (state['failure_count'] >= 3 and now_ms-state['first_failure_ms'] >= FAILURE_DELAY_MS
                and (last is None or now_ms-last >= DATA_ALERT_COOLDOWN_MS)):
            return state, 'fault'
    return state, None


def delivered(previous, event, signature, now_ms):
    state = deepcopy(previous)
    if event == 'fault':
        state.update(active_alert=True, alert_signature=signature,
                     alert_transient=bool(state.get('transient')))
        if state.get('transient'):
            state['last_data_alert_ms'] = now_ms
    elif event == 'recovery':
        state.update(active_alert=False, alert_signature=None)
    else:
        raise ValueError('unknown risk incident event')
    state['last_delivered_ms'] = now_ms
    return state
