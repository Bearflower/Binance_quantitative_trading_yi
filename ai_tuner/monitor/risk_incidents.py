"""Durable notification incidents; financial state is never softened here."""
from contextlib import closing, contextmanager
from copy import deepcopy
import os
import hashlib
import sqlite3
import json
import re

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
        pending = [*(attribution.get('pending') or []), *(attribution.get('rejected') or [])]
        details = sorted({str(r).split(':')[0] for r in pending if isinstance(r,str)}
                         | {str(r['reason']) for r in pending if isinstance(r,dict) and r.get('reason')}
                         | ({str(attribution['reason'])} if attribution.get('reason') else set()))
        symbols = sorted({str(r['symbol']) for r in pending if isinstance(r,dict) and r.get('symbol')}
                         | ({str(attribution['symbol'])} if attribution.get('symbol') else set()))
    reasons = sorted({str(r) if str(r).startswith('classic_risk_collection_failed:') else str(r).split(':')[0]
                      for r in summary.get('reasons', [])})
    if summary.get('known_breach') and 'known_breach' not in reasons:
        reasons = sorted([*reasons, 'known_breach'])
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
    if details or symbols:
        parts.append([details, symbols])
    if attribution.get('rejected'):
        parts.append({'attribution_rejected': True})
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


def _recovery_binding(summary, now_ms, authority):
    """Verify the actual financial result. Independent shadow captures cannot prove readiness."""
    account, stamp = summary.get('account_id'), summary.get('as_of_ms')
    if (not _healthy_summary(summary) or summary.get('source_gaps')
            or not isinstance(account, str) or not account.strip()
            or type(stamp) is not int or stamp < 0 or not 0 <= now_ms - stamp <= RECOVERY_MAX_GAP_MS):
        return None
    mode = summary.get('account_mode')
    if (summary['status'] == 'VERIFIED_WITH_ACCEPTED_HISTORY' or mode == 'classic'
            or str(summary.get('budget_id')).startswith(f'{account}-classic-')
            or 'policy_revision' in summary or 'acceptance_sha256' in summary
            or 'financial_evidence_verified' in summary or 'income_attribution' in summary):
        revision, digest = summary.get('policy_revision'), summary.get('acceptance_sha256')
        binding = dict(account_id=account, policy_revision=revision, acceptance_sha256=digest)
        attribution = summary.get('income_attribution') or {}
        end = attribution.get('coverage_end_ms')
        if (mode not in (None, 'classic') or type(revision) is not int or revision <= 0
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                or binding != authority or type(authority.get('policy_revision')) is not int
                or summary.get('budget_id') != f'{account}-classic-{revision}'
                or summary.get('financial_evidence_verified') is not True
                or attribution.get('ready') is not True or attribution.get('account_id') != account
                or attribution.get('receipt_sha256') != digest or type(end) is not int
                or not 0 <= stamp - end <= RECOVERY_MAX_GAP_MS):
            return None
    else:
        budget = summary.get('budget_id')
        binding = dict(account_id=account, budget_id=budget)
        if (mode not in (None, 'pm') or not isinstance(budget, str) or not budget.strip()
                or authority is not None and authority != binding):
            return None
    return binding


def _reset_recovery(record):
    record.update(recovery_first_ms=None, recovery_last_observed_ms=None,
                  recovery_first_as_of_ms=None, recovery_last_as_of_ms=None,
                  recovery_binding=None, healthy_count=0, first_healthy_ms=None)


def _recovery_ready(record, binding, as_of, now_ms, account, transient):
    """Only distinct post-fault samples under one approval can span the hold."""
    if not binding or binding['account_id'] != account:
        _reset_recovery(record)
        return False
    # Keep the watermark across resets so replaying a pair cannot restart the clock.
    watermark = record.get('recovery_watermark_ms')
    if watermark is None:  # Old checkpoints cannot prove policy continuity.
        watermark = record.get('recovery_last_as_of_ms')
    if watermark is None:
        watermark = record.get('last_seen_ms', record.get('last_delivered_ms'))
    if watermark is not None and as_of <= watermark:
        _reset_recovery(record)
        return False
    last = record.get('recovery_last_observed_ms')
    last_sample = record.get('recovery_last_as_of_ms')
    if (record.get('recovery_binding') != binding or last is None or last_sample is None
            or not 0 < now_ms - last <= RECOVERY_MAX_GAP_MS
            or not 0 < as_of - last_sample <= RECOVERY_MAX_GAP_MS):
        _reset_recovery(record)
        record.update(recovery_binding=binding, recovery_first_ms=now_ms,
                      first_healthy_ms=now_ms, recovery_first_as_of_ms=as_of)
    record.update(recovery_last_observed_ms=now_ms, recovery_last_as_of_ms=as_of,
                  recovery_watermark_ms=as_of, healthy_count=record['healthy_count'] + 1)
    delay = TRANSIENT_RECOVERY_MS if transient else RECOVERY_DELAY_MS
    return (record['healthy_count'] >= 2 and now_ms - record['recovery_first_ms'] >= delay
            and as_of - record['recovery_first_as_of_ms'] >= delay)


def advance(previous, summary, signature, now_ms, *, authority=None):
    """Return checkpoint and optional event; only delivered() acknowledges sends."""
    state = deepcopy(previous)
    state['version'] = 1
    if state.get('active_alert') and state.get('alert_transient'):
        state['transient_episode_open'] = True
    if summary.get('status') in HEALTHY and not summary.get('known_breach'):
        if _healthy_summary(summary):
            state.update(failure_count=0, first_failure_ms=None)
        if state.get('pending_faults'):
            _reset_recovery(state)
            return state, None
        if not state.get('active_alert'):
            return state, None
        ready = _recovery_ready(state, _recovery_binding(summary, now_ms, authority),
                                summary.get('as_of_ms'), now_ms, state.get('alert_account', 'default'),
                                state.get('alert_transient') or state.get('transient_episode_open'))
        return state, 'recovery' if ready else None
    _reset_recovery(state)
    state['recovery_watermark_ms'] = now_ms
    state['observation_account'] = _account(summary)
    first = state.get('first_failure_ms')
    if first is None or now_ms < first:
        state.update(first_failure_ms=now_ms, failure_count=0)
    state['failure_count'] = state.get('failure_count', 0) + 1
    transient = transient_failure(summary)
    state['transient'] = transient
    if not transient:
        if (not state.get('active_alert') or state.get('alert_signature') != signature
                or state.get('alert_transient') is True
                or state.get('alert_account', 'default') != _account(summary)):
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
        state.pop('legacy_confirmed', None)
        state.pop('alert_observed_ms', None)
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
        # 保持原故障指纹；异常文本和非标明细不能随签名进入通知文件。
        if not isinstance(kind, str) or not re.fullmatch(r'[a-zA-Z0-9_]{1,100}', kind):
            kind = 'unknown_risk_state'
        if isinstance(detail, dict):
            detail = {key: value for key, value in detail.items() if value is None or type(value) is int
                      or (isinstance(value, str) and re.fullmatch(r'[\w.:-]{1,160}', value))}
        elif detail is not None and not re.fullmatch(r'[A-Z_]{1,80}', str(detail)):
            detail = None
        signature = json.dumps([account, kind, detail], sort_keys=True, default=str)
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
                safe_reason = summary.get('collection_error_reason')
                if isinstance(safe_reason, str) and re.fullmatch(r'classic_[a-z0-9_]{1,100}', safe_reason):
                    detail['collection_error_reason'] = safe_reason
                add(kind, detail)
        else:
            add(kind)
    if not issues and summary.get('status') not in HEALTHY:
        add('unknown_risk_state', summary.get('status'))
    return issues


def stage_legacy_faults(state, summary, signature, now_ms, event):
    """仅冻结达到阈值的告警。每轮优先新故障，再轮转补发一条未确认记录。"""
    account = _account(summary)
    pending = state.setdefault('pending_faults', [])
    key = hashlib.sha256(json.dumps([account, signature]).encode()).hexdigest()
    selected = []
    if event == 'fault' and key not in state.get('legacy_confirmed', []):
        current = next((item for item in pending if item['key'] == key), None)
        if current is None:
            context = notice_context(summary)
            reasons = [r for r in summary.get('reasons', [])
                       if isinstance(r, str) and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,160}', r)]
            if summary.get('known_breach') and 'known_breach' not in reasons:
                reasons.append('known_breach')
            if (summary.get('income_attribution') or {}).get('rejected'):
                context['attribution_rejected'] = True
            safe = dict(context, account_id=account, reasons=reasons,
                        known_breach=bool(summary.get('known_breach')),
                        income_attribution=summary.get('income_attribution'))
            boundary = summary.get('unresolved_sampling_gap_through_ms')
            if type(boundary) is int:
                safe['unresolved_sampling_gap_through_ms'] = boundary
            notice = dict(key=key, id=f'{key[:24]}-{now_ms}', account=account, observed_ms=now_ms,
                          attempts=0, transient=state['transient'], context=context, reasons=reasons,
                          signature=notification_signature(safe, details=context['attribution_reasons'],
                                                           symbols=context['symbols']))
            pending.append(notice)
            current = notice
        selected.append(current)
    for item in pending:
        if item['account'] == account and item not in selected:
            selected.append(item)
            break
    for item in selected:
        item['attempts'] += 1
        pending.remove(item)
        pending.append(item)
    return selected


def acknowledge_legacy_fault(state, notice, now_ms):
    """迟到的补发回执不能覆盖更晚故障的身份或缩短既有恢复窗口。"""
    state['pending_faults'].remove(notice)
    state.setdefault('legacy_confirmed', []).append(notice['key'])
    if notice['transient']:
        state.update(transient_episode_open=True, last_data_alert_ms=now_ms)
    if not state.get('active_alert') or notice['observed_ms'] > state.get('alert_observed_ms', -1):
        state.update(active_alert=True, alert_signature=notice['signature'], alert_account=notice['account'],
                     alert_transient=notice['transient'], alert_observed_ms=notice['observed_ms'])
    state.update(last_delivered_ms=now_ms, recovery_watermark_ms=now_ms)
    _reset_recovery(state)


def migrate_v1(previous, summary):
    """Convert an acknowledged v1 fingerprint without inventing delivery receipts."""
    if previous.get('version') == 2:
        return deepcopy(previous)
    state = dict(version=2, incidents={}, last_data_alert_ms=previous.get('last_data_alert_ms'))
    # 已达到阈值的旧故障按原指纹独立迁移，不能被相同类别的已送达记录覆盖。
    for pending in previous.get('pending_faults', []):
        identity = 'v1-' + pending['id']
        when = pending['observed_ms']
        record = dict(incident_id=identity, account=pending['account'], issue_type='legacy_retry',
                      transient=pending['transient'], first_seen_ms=when, last_seen_ms=when,
                      failure_count=1, fault_delivered=False, recovery_delivered=False)
        _enqueue(record, 'fault', pending['context'], when)
        record['pending_event']['legacy_reasons'] = pending['reasons']
        state['incidents'][identity] = record
    if not previous.get('active_alert'):
        return state
    legacy = dict(account_id=previous.get('alert_account') or 'default')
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
        issues = {'legacy': dict(incident_id='legacy', account=_account(legacy),
                                 issue_type='legacy', transient=bool(previous.get('alert_transient')))}
    for identity, issue in issues.items():
        state['incidents'][identity] = dict(issue, first_seen_ms=previous.get('last_delivered_ms', 0),
            last_seen_ms=previous.get('last_delivered_ms', 0), failure_count=1,
            first_failure_ms=None, healthy_count=0, first_healthy_ms=None,
            transient_episode_open=bool(previous.get('transient_episode_open') or previous.get('alert_transient')),
            fault_delivered=True, recovery_delivered=False)
    state['migrated_from_version'] = 1
    return state


def notice_context(summary):
    """只存通知正文所需的分类、交易对和数值，排除原始证据与异常消息。"""
    attribution = summary.get('income_attribution') or {}
    items = [*(attribution.get('pending') or []), *(attribution.get('rejected') or []), attribution]
    details, symbols = set(), set()
    for item in items:
        reason = item.get('reason') if isinstance(item, dict) else item
        if isinstance(reason, str) and re.fullmatch(r'[a-zA-Z0-9_]{1,100}', reason.split(':')[0]):
            details.add(reason.split(':')[0])
        symbol = item.get('symbol') if isinstance(item, dict) else None
        if isinstance(symbol, str) and re.fullmatch(r'[A-Z0-9_]{1,40}', symbol):
            symbols.add(symbol)
    status = summary.get('status')
    code = summary.get('collection_error_code')
    result = dict(status=status if status in HEALTHY or status in ('BLOCKED_DATA', 'SAFETY_REVIEW') else 'UNKNOWN',
                  attribution_reasons=sorted(details), symbols=sorted(symbols),
                  collection_error_code=code if type(code) is int else None)
    if code == -1003 and summary.get('local_budget_yield') is True:
        result['local_budget_yield'] = True
    if attribution.get('stage') == 'request_budget' and 'classic_attribution_read_timeout' in details:
        result['attribution_budget_yield'] = True
    for key in ('max_drawdown_ratio', 'limit_ratio'):
        value = str(summary.get(key))
        result[key] = value if len(value) <= 64 and re.fullmatch(
            r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value) else None
    return result


def event_id(event):
    return f"{event['incident_id']}:{event['first_seen_ms']}:{event['kind']}"


def _enqueue(record, kind, context, now_ms):
    # 按故障期冻结通知正文。后续观测只更新记录，不重写待发消息。
    if record.get('pending_event'):
        return
    event = {key: record[key] for key in ('incident_id', 'first_seen_ms', 'last_seen_ms', 'transient')}
    issue_type = record['issue_type']
    event['issue_type'] = issue_type if re.fullmatch(r'[a-zA-Z0-9_]{1,100}', issue_type) else 'unknown_risk_state'
    # 旧版文件中的明细也按字段类型过滤，不复制交易或账户标识。
    detail = {}
    if isinstance(record.get('detail'), dict):
        for key, value in record['detail'].items():
            if ((key in ('through_ms', 'from_ms', 'code') and type(value) is int)
                    or (key == 'symbol' and isinstance(value, str) and re.fullmatch(r'[A-Z0-9_]{1,40}', value))
                    or (key == 'collection_error_reason' and isinstance(value, str)
                        and re.fullmatch(r'classic_[a-z0-9_]{1,100}', value))):
                detail[key] = value
    event.update(kind=kind, detail=detail or None, context=context, queued_ms=now_ms)
    record.update(pending_event=event, delivery_status='pending')


def _fault_due(state, record, now_ms):
    if not record['transient']:
        return True
    last = state.get('last_data_alert_ms')
    return (record['failure_count'] >= 3 and record.get('first_failure_ms') is not None
            and now_ms - record['first_failure_ms'] >= FAILURE_DELAY_MS
            and (last is None or now_ms - last >= DATA_ALERT_COOLDOWN_MS)
            and not any(r.get('account') == record.get('account') and r.get('fault_delivered')
                        and not r.get('recovery_delivered') and not r.get('transient')
                        for r in state['incidents'].values()))


class _ObservationQueue:
    """SQLite serializes concurrent writers; only the flock owner may drain."""

    def __init__(self, connection):
        self.connection = connection
        connection.execute('CREATE TABLE IF NOT EXISTS observations ('
                           'seq INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)')

    def append(self, observation):
        self.connection.execute('INSERT INTO observations (token, payload) VALUES (hex(randomblob(16)), ?)',
                                (json.dumps(observation, ensure_ascii=False),))

    def pending(self):
        return self.connection.execute('SELECT 1 FROM observations LIMIT 1').fetchone() is not None

    def first(self):
        row = self.connection.execute('SELECT token, payload FROM observations ORDER BY seq LIMIT 1').fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def remove(self, token):
        self.connection.execute('DELETE FROM observations WHERE token=?', (token,))


@contextmanager
def observation_queue(directory):
    path = directory / 'account-risk-observations.sqlite3'
    if path.is_symlink() or directory.is_symlink():
        raise ValueError('unsafe risk observation queue path')
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute('PRAGMA synchronous=FULL')
        yield _ObservationQueue(connection)


def prepare_observation(summary, now_ms, authority):
    """Queue a minimal, classified observation, never a raw financial snapshot."""
    def ms(value):
        return value if type(value) is int else None

    timings = summary.get('sample_timing_ms') or {}
    stage = summary.get('collection_stage')
    reasons = [reason for reason in summary.get('reasons', []) if isinstance(reason, str)
               and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,160}', reason)]
    return dict(observed_ms=now_ms, account_id=_account(summary), issues=_issues(summary),
                context=notice_context(summary), binding=_recovery_binding(summary, now_ms, authority),
                as_of_ms=ms(summary.get('as_of_ms')), reasons=reasons,
                coverage_end_ms=ms((summary.get('income_attribution') or {}).get('coverage_end_ms')),
                collection_elapsed_ms=ms(summary.get('collection_elapsed_ms')),
                collection_stage=stage if isinstance(stage, str) and re.fullmatch('[a-z_]{1,64}', stage) else None,
                sample_timing_ms={k: v for k, v in timings.items()
                                  if re.fullmatch('[a-z_]{1,64}', k) and type(v) is int} or None)


def advance_events(previous, summary, now_ms, *, authority=None):
    return consume_observation(previous, prepare_observation(summary, now_ms, authority), authority)


def consume_observation(previous, observation, authority):
    """Recheck authorization on drain, including after a policy change or restart."""
    state = migrate_v1(previous, observation)
    incidents = state['incidents']
    current = observation['issues']
    now_ms, account = observation['observed_ms'], observation['account_id']
    context, binding = observation['context'], observation['binding']
    healthy = bool(binding and not current and (
        binding == authority or authority is None and 'budget_id' in binding))
    for identity, issue in current.items():
        record = incidents.get(identity)
        if record is None or record.get('recovery_delivered'):
            # 时钟回拨或同毫秒复发也不能让旧回执命中新故障。
            first_seen = now_ms if record is None else max(now_ms, record['first_seen_ms'] + 1)
            record = dict(issue, first_seen_ms=first_seen, first_failure_ms=now_ms,
                          failure_count=0, fault_delivered=False, recovery_delivered=False)
            incidents[identity] = record
        first = record.get('first_failure_ms')
        if first is None or now_ms < first:
            record.update(first_failure_ms=now_ms, failure_count=0)
        record.update(last_seen_ms=now_ms, healthy_count=0, first_healthy_ms=None)
        record['failure_count'] += 1
        if not record.get('fault_delivered') and not record.get('pending_event'):
            if record['transient'] and (state.get('last_data_alert_ms') or 0) > now_ms:
                state['last_data_alert_ms'] = now_ms
            if _fault_due(state, record, now_ms):
                _enqueue(record, 'fault', context, now_ms)

    faults, active, ready = [], [], []
    for identity, record in incidents.items():
        same_account = record.get('account', 'default') == account
        if identity not in current:
            # 旧版 v2 没有待发快照。只补发确已达到阈值的故障，不能套用本轮健康数据。
            if (not record.get('fault_delivered') and not record.get('pending_event')
                    and _fault_due(state, record, record['last_seen_ms'])):
                _enqueue(record, 'fault', notice_context({}), record['last_seen_ms'])
            record.update(failure_count=0, first_failure_ms=None)
        if not healthy or not same_account:
            _reset_recovery(record)
            if same_account and current:
                record['recovery_watermark_ms'] = now_ms
            if (record.get('pending_event') or {}).get('kind') == 'recovery':
                record.pop('pending_event')
                record['delivery_status'] = 'cancelled'
        if not same_account or record.get('recovery_delivered'):
            continue
        if not record.get('fault_delivered'):
            if record.get('pending_event'):
                faults.append(record['pending_event'])
            continue
        if not healthy:
            continue
        active.append(record)
        if _recovery_ready(record, binding, observation['as_of_ms'], now_ms, account,
                           record.get('transient') or record.get('transient_episode_open')):
            ready.append(record)

    # 账户恢复是一条合并消息，所有故障必须已确认且同时满足各自的恢复时长。
    if faults or len(ready) != len(active):
        for record in active:
            if record.pop('pending_event', None):
                record['delivery_status'] = 'cancelled'
        return state, deepcopy(faults)
    for record in ready:
        _enqueue(record, 'recovery', context, now_ms)
    return state, deepcopy([record['pending_event'] for record in ready])


def record_delivery(previous, events, status, now_ms):
    """同一次发送的回执一起落盘，迟到、重复或失配的回执不能推进状态。"""
    if status not in ('unknown', 'failed', 'delivered'):
        raise ValueError('无效的风险通知投递状态')
    state = deepcopy(previous)
    for event in events:
        record = state['incidents'].get(event['incident_id'])
        pending = (record or {}).get('pending_event')
        # 同一故障的恢复撤销后可能重新排队，另核对排队时间以拒绝旧恢复回执。
        if not pending or record['first_seen_ms'] != event.get('first_seen_ms'):
            continue
        if any(pending[key] != event.get(key) for key in ('incident_id', 'first_seen_ms', 'kind', 'queued_ms')):
            continue
        record['delivery_status'] = status
        if status != 'delivered':
            continue
        record.pop('pending_event')
        if event['kind'] == 'fault':
            record['fault_delivered'] = True
            if record.get('transient'):
                state['last_data_alert_ms'] = now_ms
        elif event['kind'] == 'recovery':
            if not record.get('fault_delivered'):
                raise ValueError('未送达的故障不能确认恢复')
            record['recovery_delivered'] = True
        record['last_delivered_ms'] = now_ms
    return state


def delivered_event(previous, event, now_ms):
    return record_delivery(previous, [event], 'delivered', now_ms)
