"""对指定历史缺口执行有时限的开仓授权，保留原始风险锁。"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re

from .decision_capture import canonical_payload
from .equity_evidence import canonical
from .equity_history_gap import apply_conservative_bounds
from .equity_reconciliation import effective_checkpoints
from .loss_gate import LossGateState
from .loss_gate_repository import ledger_from_dict

KIND = 'hrs_temporary_gap_risk_authorization_v1'
EVIDENCE_KIND = 'temporary_gap_risk_authorization'
MAX_DURATION = timedelta(days=7)
ROLLING_REASONS = frozenset({
    'inception_segment_drawdown_latched', 'rolling_30_day_drawdown_latched',
    'observed_history_accepted_gaps_drawdown_latched',
})


def instant(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('temporary_gap_authorization_clock')
    return value.astimezone(timezone.utc)


def validate_authorization(row, *, account, segment, now):
    payload = json.loads(row['payload']) if isinstance(row['payload'], str) else row['payload']
    if canonical_payload(payload)[1] != row['payload_sha256']:
        raise ValueError('temporary_gap_authorization_hash')
    if payload.get('kind') != KIND or payload.get('account_id') != account or payload.get('segment_id') != segment:
        raise ValueError('temporary_gap_authorization_identity')
    if type(payload.get('enabled')) is not bool:
        raise ValueError('temporary_gap_authorization_enabled')
    start, end = instant(payload['effective_at']), instant(payload['expires_at'])
    if not instant(row['available_at']) <= start < end <= start + MAX_DURATION:
        raise ValueError('temporary_gap_authorization_duration')
    hashes = payload.get('receipt_sha256')
    if (not isinstance(hashes, list) or len(hashes) != 2 or len(set(hashes)) != 2
            or any(not isinstance(h, str) or not re.fullmatch('[a-f0-9]{64}', h) for h in hashes)
            or not isinstance(payload.get('approval_ref'), str) or not payload['approval_ref'].strip()):
        raise ValueError('temporary_gap_authorization_scope')
    return payload if payload['enabled'] and start <= instant(now) < end else None


def apply_authorization(payload, *, result, gate, ledger, samples, source):
    """从原始数据重新检查全部已观测净值及未豁免边界。"""
    if result.get('ready') is not True or not result.get('reasons') or not set(result['reasons']) <= ROLLING_REASONS:
        return dict(result), 'other_gate_denied'
    refs = {r['receipt_sha256']: r for r in source['receipts']}
    waived = set(payload['receipt_sha256'])
    if not waived <= refs.keys():
        raise ValueError('temporary_gap_authorization_receipt_missing')
    for digest in waived:
        ref = refs[digest]
        raw = ref['receipt']
        if (canonical(raw)[1] != digest or raw.get('account_id') != payload['account_id']
                or raw.get('segment_id') != payload['segment_id']
                or raw.get('kind') != 'accepted_live_mark_gap_v1'
                or instant(ref['available_at']) > instant(payload['effective_at'])):
            raise ValueError('temporary_gap_authorization_receipt_invalid')
    bounds = source['bounds']
    if not waived <= {b['receipt_sha256'] for b in bounds}:
        raise ValueError('temporary_gap_authorization_bounds_missing')
    active_bounds = [b for b in bounds if b['receipt_sha256'] not in waived]
    checked = apply_conservative_bounds(replace(gate, rolling_latched=False, rolling_latch_scope=None),
                                        ledger, samples, active_bounds)
    if checked.rolling_latched or checked.daily_latched:
        return dict(result), 'remaining_risk_latched'
    updated = dict(result, allowed=True, reasons=[], current_status='TEMPORARY_HISTORY_GAP_AUTHORIZED')
    return updated, 'active'


async def apply_temporary_gap_waiver(connection, account, result, evidence, *, now):
    """授权和权益投影共用原事务，到期后的投影恢复拒绝。"""
    # 普通拒绝与正常放行应直接发布原结果，只有指定历史锁进入授权核验。
    if (result.get('ready') is not True or not result.get('reasons')
            or not set(result['reasons']) <= ROLLING_REASONS):
        return result, None
    row = await connection.fetchrow("""SELECT evidence_id,payload,payload_sha256,available_at
        FROM hrs.hrs_decision_evidence WHERE kind=$1 AND payload->>'account_id'=$2
        ORDER BY available_at DESC,evidence_id DESC LIMIT 1""", EVIDENCE_KIND, account)
    if row is None:
        return result, None
    payload = validate_authorization(dict(row), account=account, segment=evidence.get('segment_id'), now=now)
    if payload is None:
        return result, None
    if instant(evidence['as_of']) < instant(payload['effective_at']):
        return result, None
    stored = await connection.fetchrow('SELECT ledger_state,gate_state FROM trading.hrs_loss_gate_state WHERE account_id=$1', account)
    ledger_raw = json.loads(stored['ledger_state']) if isinstance(stored['ledger_state'], str) else stored['ledger_state']
    gate_raw = json.loads(stored['gate_state']) if isinstance(stored['gate_state'], str) else stored['gate_state']
    ledger = ledger_from_dict(ledger_raw)
    gate = LossGateState.from_dict(gate_raw)
    if ledger.segment_id != payload['segment_id'] or ledger.as_of != instant(evidence['as_of']):
        raise ValueError('temporary_gap_authorization_ledger_changed')
    samples = await effective_checkpoints(connection, account, ledger.segment_id)
    source = evidence.get('history_gap_bounds')
    if source is None:
        raise ValueError('temporary_gap_authorization_bounds_unavailable')
    updated, status = apply_authorization(payload, result=result, gate=gate, ledger=ledger, samples=samples, source=source)
    evidence['temporary_gap_waiver'] = dict(status=status, permit_evidence_id=row['evidence_id'],
        permit_sha256=row['payload_sha256'], permit=payload, original_result=dict(result))
    evidence['result'] = updated
    return updated, instant(payload['expires_at']) if status == 'active' else None
