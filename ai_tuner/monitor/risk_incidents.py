"""Durable notification incidents; financial state is never softened here."""
from copy import deepcopy
import json

HEALTHY = frozenset(('VERIFIED', 'VERIFIED_WITH_ACCEPTED_HISTORY'))
TRANSIENT_ATTRIBUTION = frozenset((
    'classic_native_watermark_stale', 'post_cutoff_fill', 'classic_attribution_read_timeout',
))
FAILURE_DELAY_MS = 120000  # three minute-spaced observations
RECOVERY_DELAY_MS = 60000  # two minute-spaced healthy observations
DATA_ALERT_COOLDOWN_MS = 3600000
TRANSIENT_RECOVERY_MS = 15 * 60000
RECOVERY_MAX_GAP_MS = 120000


def transient_failure(summary):
    if (summary.get('status') != 'BLOCKED_DATA' or summary.get('known_breach')
            or (summary.get('income_attribution') or {}).get('rejected')):
        return False
    reasons = summary.get('reasons', [])
    if reasons == ['current_income_attribution_pending']:
        attribution = summary.get('income_attribution') or {}
        pending = attribution.get('pending', [])
        if attribution.get('rejected'):
            return False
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


def notification_signature(summary, *, details=None, symbols=None):
    """Stable notice identity only; retain the original financial evidence."""
    attribution = summary.get('income_attribution') or {}
    if details is None:
        pending = attribution.get('pending', [])
        details = sorted({str(r).split(':')[0] for r in pending if isinstance(r,str)}
                         | {str(r['reason']) for r in pending if isinstance(r,dict) and r.get('reason')}
                         | ({str(attribution['reason'])} if attribution.get('reason') else set()))
        symbols = sorted({str(r['symbol']) for r in pending if isinstance(r,dict) and r.get('symbol')}
                         | ({str(attribution['symbol'])} if attribution.get('symbol') else set()))
    reasons = sorted({str(r) if str(r).startswith('classic_risk_collection_failed:') else str(r).split(':')[0]
                      for r in summary.get('reasons', [])})
    boundary = summary.get('unresolved_sampling_gap_through_ms')
    same_gap = (summary.get('status') == 'BLOCKED_DATA' and not summary.get('known_breach')
                and type(boundary) is int and boundary > 0)
    transient_overlay = (reasons == ['classic_sampling_gap','current_income_attribution_pending']
                         and bool(details) and set(details) <= TRANSIENT_ATTRIBUTION
                         and not attribution.get('rejected')
                         and all(isinstance(r,str) for r in attribution.get('pending', [])))
    if same_gap and transient_overlay:
        reasons, details, symbols = ['classic_sampling_gap'], [], []
    parts = [summary['status'], reasons]
    if details:
        parts.append([details, symbols])
    if type(summary.get('collection_error_code')) is int:
        parts.append(summary['collection_error_code'])
    if same_gap and 'classic_sampling_gap' in reasons:
        parts.append({'sampling_gap_through_ms':boundary})
    return json.dumps(parts,sort_keys=True)



def _account(summary):
    return summary.get('account_id') or summary.get('account_identity') or 'default'


def _healthy_summary(summary):
    attribution = summary.get('income_attribution') or {}
    return (summary.get('status') in HEALTHY and not summary.get('known_breach')
            and not summary.get('reasons') and not summary.get('unresolved_sampling_gap_through_ms')
            and not attribution.get('pending') and not attribution.get('rejected')
            and not attribution.get('reason') and attribution.get('ready') is not False
            and summary.get('financial_evidence_verified') is not False
            and summary.get('capture_available') is not False
            and summary.get('latest_capture_available') is not False)


def _reset_transient_recovery(record):
    record.update(recovery_first_ms=None, recovery_last_observed_ms=None,
                  recovery_last_as_of_ms=None)


def _transient_recovery_ready(record, summary, now_ms, account):
    """A persisted fifteen-minute run of fresh, distinct observations.

    A restart preserves progress only when the next observation remains within
    the continuity bound. Wall-clock elapsed time alone never proves recovery.
    """
    as_of = summary.get('as_of_ms')
    if (not _healthy_summary(summary)
            or not isinstance(summary.get('account_id'), str) or not summary['account_id'].strip()
            or _account(summary) != account
            or type(as_of) is not int or not 0 <= now_ms-as_of <= RECOVERY_MAX_GAP_MS):
        _reset_transient_recovery(record)
        return False
    last = record.get('recovery_last_observed_ms')
    last_as_of = record.get('recovery_last_as_of_ms')
    if (last is not None and (now_ms <= last or now_ms-last > RECOVERY_MAX_GAP_MS)
            or last_as_of is not None and as_of <= last_as_of):
        _reset_transient_recovery(record)
        # The repeated/stale observation cannot seed a fresh recovery interval.
        if last_as_of is not None and as_of <= last_as_of:
            return False
    if record.get('recovery_first_ms') is None:
        record['recovery_first_ms'] = now_ms
    record.update(recovery_last_observed_ms=now_ms, recovery_last_as_of_ms=as_of)
    return now_ms-record['recovery_first_ms'] >= TRANSIENT_RECOVERY_MS


def advance(previous, summary, signature, now_ms):
    """Return checkpoint and optional event; only delivered() acknowledges sends."""
    state = deepcopy(previous)
    state['version'] = 1
    if state.get('active_alert') and state.get('alert_transient'):
        state['transient_episode_open'] = True
    if (summary.get('status') in HEALTHY and not summary.get('known_breach')
            and not _healthy_summary(summary)):
        _reset_transient_recovery(state)
        state.update(healthy_count=0, first_healthy_ms=None)
        return state, None
    if _healthy_summary(summary):
        state.update(failure_count=0, first_failure_ms=None)
        if state.get('active_alert') and (state.get('alert_transient') or state.get('transient_episode_open')):
            ready = _transient_recovery_ready(state, summary, now_ms, state.get('alert_account', 'default'))
            return state, 'recovery' if ready else None
        first = state.get('first_healthy_ms')
        if first is None or now_ms < first:
            state.update(first_healthy_ms=now_ms, healthy_count=0)
        state['healthy_count'] = state.get('healthy_count', 0) + 1
        if (state.get('active_alert') and state['healthy_count'] >= 2
                and now_ms-state['first_healthy_ms'] >= RECOVERY_DELAY_MS):
            return state, 'recovery'
        return state, None
    _reset_transient_recovery(state)
    state.update(healthy_count=0, first_healthy_ms=None)
    state['observation_account'] = _account(summary)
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
                     alert_transient=bool(state.get('transient')),
                     alert_account=state.get('observation_account', 'default'))
        state['transient_episode_open'] = bool(state.get('transient_episode_open') or state.get('transient'))
        if state.get('transient'):
            state['last_data_alert_ms'] = now_ms
    elif event == 'recovery':
        state.update(active_alert=False, alert_signature=None, transient_episode_open=False)
    else:
        raise ValueError('unknown risk incident event')
    state['last_delivered_ms'] = now_ms
    return state


# Version 2 is an event collection. The v1 functions above remain available to
# callers during rollout; new callers must acknowledge individual events.
def _issues(summary):
    import hashlib
    account = summary.get('account_id') or summary.get('account_identity') or 'default'
    issues = {}

    def add(kind, detail=None, transient=False):
        signature = json.dumps([account, kind, detail], sort_keys=True, default=str)
        identity = hashlib.sha256(signature.encode()).hexdigest()[:24]
        issues[identity] = dict(incident_id=identity, signature=signature,
                               issue_type=kind, account=account, transient=transient, detail=detail)

    boundary = summary.get('unresolved_sampling_gap_through_ms')
    if type(boundary) is int and boundary > 0:
        add('classic_sampling_gap', {'through_ms': boundary,
            'from_ms': summary.get('unresolved_sampling_gap_from_ms')})
    if summary.get('known_breach') or summary.get('status') == 'SAFETY_REVIEW':
        # Changes in the measured ratio are evidence updates, not new incidents.
        add('known_breach')
    attribution = summary.get('income_attribution') or {}
    for reason in summary.get('reasons', []):
        reason = str(reason)
        kind = reason.split(':')[0]
        if kind == 'classic_sampling_gap':
            if not (type(boundary) is int and boundary > 0):
                add(kind)
        elif kind == 'current_income_attribution_pending':
            details = list(attribution.get('pending') or []) + list(attribution.get('rejected') or [])
            if attribution.get('reason'):
                details.append(attribution['reason'])
            if not details:
                add(kind)
            structured_reasons = {item.get('reason') for item in details if isinstance(item, dict)}
            for item in details:
                if isinstance(item, str) and item.split(':')[0] in structured_reasons:
                    continue
                detail_kind = item.get('reason', kind) if isinstance(item, dict) else str(item).split(':')[0]
                if detail_kind in TRANSIENT_ATTRIBUTION:
                    add('data_unavailable', transient=True)
                else:
                    # Explicit conflict IDs identify the issue; otherwise symbol is
                    # necessary to distinguish independent ownership failures.
                    conflict = ({key: item[key] for key in ('conflict_id', 'order_id', 'trade_id', 'owner_id',
                                                                       'tran_id', 'income_type', 'account_id')
                                 if item.get(key) is not None} if isinstance(item, dict) else {})
                    if isinstance(item, dict) and item.get('symbol') and not item.get('conflict_id'):
                        conflict['symbol'] = item['symbol']
                    add(detail_kind, conflict or None)
        elif kind == 'classic_risk_collection_failed':
            single = dict(summary, reasons=[reason], known_breach=None, status='BLOCKED_DATA')
            if transient_failure(single):
                add('data_unavailable', transient=True)
            else:
                detail = {'reason': reason, 'code': summary.get('collection_error_code')}
                # The collector supplies an allowlisted reason, never exception text.
                # Defensively reject URLs/messages even from malformed summaries.
                import re
                safe_reason = summary.get('collection_error_reason')
                if isinstance(safe_reason, str) and re.fullmatch(r'classic_[a-z0-9_]{1,100}', safe_reason):
                    detail['collection_error_reason'] = safe_reason
                add(kind, detail)
        else:
            add(kind)
    if not issues and summary.get('status') not in HEALTHY:
        add('unknown_risk_state', summary.get('status'))
    return issues


def migrate_v1(previous, summary):
    """Convert an acknowledged v1 fingerprint without inventing delivery receipts."""
    if previous.get('version') == 2:
        return deepcopy(previous)
    state = dict(version=2, incidents={}, last_data_alert_ms=previous.get('last_data_alert_ms'))
    if not previous.get('active_alert'):
        return state
    legacy = dict(summary)
    try:
        parts = json.loads(previous.get('alert_signature') or '')
        legacy.update(status=parts[0], reasons=parts[1], known_breach=None,
                      income_attribution={}, unresolved_sampling_gap_through_ms=None)
        for part in parts[2:]:
            if isinstance(part, dict) and 'sampling_gap_through_ms' in part:
                legacy['unresolved_sampling_gap_through_ms'] = part['sampling_gap_through_ms']
            elif isinstance(part, list) and part and isinstance(part[0], list):
                legacy['income_attribution'] = {'pending': part[0]}
            elif type(part) is int:
                legacy['collection_error_code'] = part
        issues = _issues(legacy)
    except (ValueError, TypeError, IndexError, KeyError):
        # Unparseable historical notices cannot safely acknowledge a new issue.
        issues = {'legacy': dict(incident_id='legacy', signature=previous.get('alert_signature'),
                                 issue_type='legacy', transient=bool(previous.get('alert_transient')))}
    for identity, issue in issues.items():
        state['incidents'][identity] = dict(issue, first_seen_ms=previous.get('last_delivered_ms', 0),
            last_seen_ms=previous.get('last_delivered_ms', 0), failure_count=1,
            first_failure_ms=None, healthy_count=0, first_healthy_ms=None,
            fault_delivered=True, recovery_delivered=False)
    state['migrated_from_version'] = 1
    return state


def advance_events(previous, summary, now_ms):
    """Pure event-set transition; persist returned state before sending notices.

    A missing observation is not evidence of recovery. Recovery currently requires
    stable fresh observations (fifteen minutes for transient issues), so a partial repair never announces
    that the account recovered while other evidence remains blocked.
    """
    state = migrate_v1(previous, summary)
    incidents = state['incidents']
    current = _issues(summary)
    capture_available = (summary.get('capture_available') is not False
        and summary.get('latest_capture_available') is not False
        and not any(str(r).startswith('classic_risk_collection_failed:') for r in summary.get('reasons', [])))
    healthy = _healthy_summary(summary) and not current and capture_available
    events = []
    for identity, issue in current.items():
        record = incidents.get(identity)
        if record is None or record.get('recovery_delivered'):
            record = dict(issue, first_seen_ms=now_ms, first_failure_ms=now_ms,
                failure_count=0, fault_delivered=False, recovery_delivered=False)
            incidents[identity] = record
        first = record.get('first_failure_ms')
        if first is None or now_ms < first:
            record.update(first_failure_ms=now_ms, failure_count=0)
        _reset_transient_recovery(record)
        record.update(last_seen_ms=now_ms, healthy_count=0, first_healthy_ms=None)
        record['failure_count'] += 1
        if record.get('fault_delivered'):
            continue
        if issue['transient']:
            last = state.get('last_data_alert_ms')
            if last is not None and last > now_ms:
                state['last_data_alert_ms'] = last = now_ms
            if (record['failure_count'] < 3 or now_ms-record['first_failure_ms'] < FAILURE_DELAY_MS
                    or (last is not None and now_ms-last < DATA_ALERT_COOLDOWN_MS)):
                continue
            # Transient overlays do not create reminders for an already-open issue.
            if any(r.get('fault_delivered') and not r.get('recovery_delivered')
                   and not r.get('transient') for r in incidents.values()):
                continue
        events.append(dict(record, kind='fault'))
    for identity, record in incidents.items():
        if identity in current:
            continue
        record.update(failure_count=0, first_failure_ms=None)
        account = summary.get('account_id') or summary.get('account_identity') or 'default'
        if not healthy or record.get('account', account) != account:
            _reset_transient_recovery(record)
            record.update(healthy_count=0, first_healthy_ms=None)
            continue
        if not record.get('fault_delivered') or record.get('recovery_delivered'):
            continue
        if record.get('transient'):
            if _transient_recovery_ready(record, summary, now_ms, record.get('account', 'default')):
                events.append(dict(record, kind='recovery'))
            continue
        first = record.get('first_healthy_ms')
        if first is None or now_ms < first:
            record.update(first_healthy_ms=now_ms, healthy_count=0)
        record['healthy_count'] = record.get('healthy_count', 0) + 1
        if record['healthy_count'] >= 2 and now_ms-record['first_healthy_ms'] >= RECOVERY_DELAY_MS:
            events.append(dict(record, kind='recovery'))
    recovering = {event['incident_id'] for event in events if event['kind'] == 'recovery'}
    if any(record.get('transient') and record.get('fault_delivered')
           and not record.get('recovery_delivered') and identity not in recovering
           for identity, record in incidents.items()):
        # The caller aggregates recovery as an account-level message. Do not
        # announce it while an acknowledged transient episode is still open.
        events = [event for event in events if event['kind'] != 'recovery']
    return state, events


def delivered_event(previous, event, now_ms):
    """Acknowledge one successfully delivered event (call under the DB claim)."""
    state = deepcopy(previous)
    record = state['incidents'][event['incident_id']]
    if event['kind'] == 'fault':
        record['fault_delivered'] = True
        if record.get('transient'):
            state['last_data_alert_ms'] = now_ms
    elif event['kind'] == 'recovery':
        if not record.get('fault_delivered'):
            raise ValueError('cannot recover an undelivered fault')
        record['recovery_delivered'] = True
    else:
        raise ValueError('unknown risk incident event')
    record['last_delivered_ms'] = now_ms
    return state
