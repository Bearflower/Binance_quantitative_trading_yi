"""发布验收只重算真实证书及新鲜权益投影，绝不解除原风险拒绝。"""
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]


def require(value, message):
    if not value:
        raise RuntimeError(message)


def ms(value):
    if type(value) is int:
        return value
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(isinstance(value, datetime) and value.tzinfo is not None, 'aware evidence timestamp required')
    return int(value.timestamp()*1000)


def select_certificate(snapshot, ident, frozen, validator):
    """传给权威 validator 的历史完整保留；只选择确含当前新 boot 的窗口。"""
    try:
        account = frozen.get('account_id', 'default')
        runtime, facts = snapshot['runtime'], snapshot['facts']
        boundaries = [f for f in facts if f['kind'] == 'capture_boundary' and f['account_id'] == account
                      and str(f['id']) == str(frozen['boundary_id'])]
        if len(boundaries) != 1:
            return None
        boundary = boundaries[0]
        if (boundary['payload']['profile_hash'], boundary['payload']['installation_baseline_digest']) != (frozen['profile_hash'], frozen['baseline_digest']):
            return None
        admissions = [a for a in runtime['admissions'] if a['account_id'] == account]
        own = [a for a in admissions if a['container_id'] == ident and a['slot_id'] == frozen['slot']
               and str(a['profile_boundary_id']) == str(frozen['boundary_id']) and a['profile_hash'] == frozen['profile_hash']]
        if len(own) != 1:
            return None
        admission = own[0]
        boots = [b for b in runtime['boots'] if b['account_id'] == account]
        own_boots = [b for b in boots if b['slot_id'] == admission['slot_id'] and b['generation'] == admission['generation']
                     and b['created_by'] == 'trading_user']
        if len(own_boots) != 1 or any(e['kind'] in ('missing', 'source_denied', 'continuity_gap')
            for e in runtime['events'] if e['account_id'] == account and e['slot_id'] == admission['slot_id'] and e['generation'] == admission['generation']):
            return None
        anchor = max([ms(boundary['observed_at'])] + [ms(a['admitted_at']) for a in admissions]
                     + [ms(b['claimed_at']) for b in boots]) + 1
        candidates = [f for f in facts if f['kind'] == 'protocol_window' and f['account_id'] == account]
        for fact in reversed(candidates):
            proof = validator(fact, facts, runtime, account)
            if proof is None:
                continue
            if (str(proof['capture_boundary_id']) != str(frozen['boundary_id']) or proof['profile_hash'] != frozen['profile_hash']
                or proof['baseline_digest'] != frozen['baseline_digest'] or not anchor <= proof['start_ms'] < proof['end_ms']
                or not proof['end_ms'] + 120000 <= proof['cutoff_ms'] <= ms(snapshot['observed_at'])):
                continue
            return dict(certificate_id=fact['id'], source_id=proof['source_id'], start_ms=proof['start_ms'],
                        end_ms=proof['end_ms'], cutoff_ms=proof['cutoff_ms'], profile_hash=proof['profile_hash'],
                        baseline_digest=proof['baseline_digest'], generation=admission['generation'],
                        admission_id=admission['id'], boot_id=own_boots[0]['boot_id'], container_id=ident)
    except (KeyError, ValueError, TypeError):
        return None
    return None


def validate_equity(row, inherited, digest):
    require(isinstance(row, dict) and row['account_id'] == 'default' and row['ready'] is True,
            'fresh HRS equity gate is not ready')
    now, start, expiry = map(ms, (row['checked_at'], row['as_of'], row['valid_until']))
    require(start <= now < expiry and 0 < expiry-start <= 120000, 'HRS equity gate stale or invalid')
    require(row['policy_revision'] == row['active_policy_revision'] and row['policy_revision'] == inherited.get('policy_revision', row['policy_revision']), 'HRS active equity policy changed')
    payload = row['payload']
    require(payload['account_id'] == 'default' and digest(payload) == row['evidence_sha256']
            and ms(row['evidence_as_of']) == start and start <= ms(row['evidence_available_at']) <= now,
            'HRS immutable equity parent mismatch')
    require(0 <= now-ms(payload['capture']['captured_at']) < 120000, 'HRS capture stale or missing')
    result = payload['result']
    require(result['ready'] is True and result['allowed'] == row['allowed'] and result['reasons'] == row['reasons'],
            'HRS equity projection differs from immutable parent')
    require(row['allowed'] is inherited['allowed'] and row['gate_state']['rolling_latched'] is inherited['rolling_latched']
            and row['gate_state']['rolling_latch_scope'] == inherited['rolling_latch_scope'], 'inherited HRS risk denial changed')
    return dict(ready=True, allowed=row['allowed'], rolling_latched=row['gate_state']['rolling_latched'],
                rolling_latch_scope=row['gate_state']['rolling_latch_scope'], reasons=row['reasons'],
                policy_revision=row['policy_revision'], evidence_sha256=row['evidence_sha256'],
                as_of_ms=start, checked_at_ms=now, valid_until_ms=expiry)


def collect_certificate(session, ident, frozen, *, allow_publish=True):
    from scripts import hrs_entry_protocol_publish as publisher
    snapshot = publisher._snapshot(session, frozen.get('account_id', 'default'))
    snapshot['runtime']['audit_healthy'] = publisher._catalog_healthy(session)
    require(snapshot['runtime']['audit_healthy'], 'runtime/capture immutability audit failed')
    proof = select_certificate(snapshot, ident, frozen, publisher._certificate.validate_certificate)
    if proof is not None or not allow_publish:
        return proof
    # 仅调用原独立 reviewer；WAITING 绝不当成已取得证书。
    result = publisher.publish(session, publisher.DockerHost(), account_id=frozen.get('account_id', 'default'),
                               auto=True, boundary_id=frozen['boundary_id'])
    require(result['status'] != 'BLOCKED_DATA', 'original certificate publisher denied release evidence')
    return collect_certificate(session, ident, frozen, allow_publish=False)


def collect_equity(session, inherited):
    from strategies.hrs.equity_evidence import canonical
    row = session.query_json("""SELECT json_build_object('account_id',g.account_id,'checked_at',clock_timestamp(),
      'as_of',g.as_of,'valid_until',g.valid_until,'ready',g.ready,'allowed',g.allowed,'reasons',g.reasons,
      'policy_revision',g.policy_revision,'active_policy_revision',a.revision,'evidence_sha256',g.evidence_sha256,
      'evidence_as_of',e.as_of,'evidence_available_at',e.available_at,'payload',e.payload::text,
      'gate_state',json_build_object('rolling_latched',l.gate_state->'rolling_latched','rolling_latch_scope',l.gate_state->'rolling_latch_scope'))
      FROM trading.strategy_equity_gate g LEFT JOIN trading.hrs_equity_evidence e
       ON e.account_id=g.account_id AND e.evidence_sha256=g.evidence_sha256
      LEFT JOIN trading.hrs_loss_gate_state l ON l.account_id=g.account_id
      LEFT JOIN trading.strategy_risk_active a ON a.account_id=g.account_id AND a.strategy_id=g.strategy_id
      WHERE g.account_id='default' AND g.strategy_id='hrs'""")
    if isinstance(row, dict) and isinstance(row.get('payload'), str):
        # 与生产 equity_service 的 JSON 解码一致，避免 PsqlSession Decimal 改变原 float 的哈希类型。
        row['payload'] = json.loads(row['payload'])
    return validate_equity(row, inherited, lambda payload: canonical(payload)[1])


def freeze_protocol(session, frozen):
    from scripts import hrs_entry_protocol_publish as publisher
    from scripts.hrs_entry_protocol_host import host_epoch
    account = frozen.get('account_id', 'default')
    require(account == 'default', 'reviewed HRS account changed')
    value = session.query_json("SELECT json_build_object('facts',COALESCE(json_agg(row_to_json(t) ORDER BY id),'[]'::json)) FROM "
        "(SELECT * FROM trading.entry_activity_source_fact WHERE account_id='default' AND kind='capture_boundary') t")
    boundary = publisher._profile(value['facts'], account, None)
    payload = boundary['payload']
    require(str(boundary['id']) == str(frozen['boundary_id']) and payload['profile_hash'] == frozen['profile_hash']
            and payload['installation_baseline_digest'] == frozen['baseline_digest'] and payload['guard_files'] == frozen['guard_files'],
            'active HRS protocol profile changed')
    require(all(payload[k] == v for k,v in host_epoch().items()), 'HRS protocol host epoch changed')
    return dict(boundary_id=boundary['id'], profile_hash=payload['profile_hash'],
                baseline_digest=payload['installation_baseline_digest'], guard_files=payload['guard_files'])


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    from scripts.hrs_entry_protocol_host import PsqlSession
    value = json.load(sys.stdin)
    with PsqlSession() as session:
        protocol = freeze_protocol(session, value['protocol'])
        if value.get('check') == 'protocol':
            result = dict(protocol=protocol)
        else:
            certificate = collect_certificate(session, value['container_id'], value['protocol'])
            require(certificate is not None, 'new generation settled recomputable certificate missing')
            equity = collect_equity(session, value['risk_state'])
            result = dict(protocol=protocol, certificate=certificate, equity=equity)
    print(json.dumps(result))
