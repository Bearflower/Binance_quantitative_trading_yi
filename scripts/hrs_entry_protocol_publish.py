#!/usr/bin/env python3
"""Independent host reviewer: observe managed runtimes, then certify under a fence.

No profiles, boundaries, boot claims or exchange actions are created here. A denied
observation is durable; recovery requires separately reviewed runtime rearm.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.hrs_entry_protocol_host import (DockerHost, PsqlSession, HostAdapterError, CopyLimitError,
    quote, json_literal, source_failure_diagnostic)
from strategies.hrs.entry_protocol_contract import GUARD_FILES, VERSION, RUNTIME_AUDIT_SQL, digest, profile_digest, normalize

# rearm 授权参数的协议安全边界（host 侧脚本共享；不进配置文件）
REARM_AUTHORIZED_BY_MAX = 64
REARM_REASON_MAX = 256


def validate_rearm_args(authorized_by, reason):
    """成对非空 + 长度受限 + 可打印 Unicode（禁控制字符/换行/制表）。"""
    def ok(value, limit):
        return (isinstance(value, str) and bool(value) and value == value.strip()
                and len(value) <= limit and value.isprintable())
    return ok(authorized_by, REARM_AUTHORIZED_BY_MAX) and ok(reason, REARM_REASON_MAX)


# Import only the pure validator, not ai_tuner's scheduler/application package.
_spec = importlib.util.spec_from_file_location('_host_entry_protocol_certificate', ROOT / 'ai_tuner/allocation/entry_protocol.py')
_certificate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_certificate)
build_certificate = _certificate.build_certificate
validated_terminal_stop = _certificate.validated_terminal_stop

CAPTURE_AUDIT_SQL = """
WITH expected(rel,name,bits,fn) AS (VALUES
 ('trading.entry_risk_reservation','entry_activity_capture_intent',31,'capture_entry_activity_intent'),
 ('trading.entry_activity_source_fact','entry_activity_source_fact_immutable',27,'reject_entry_activity_mutation'),
 ('trading.entry_activity_source_fact','entry_activity_source_fact_no_truncate',34,'reject_entry_activity_mutation'),
 ('trading.entry_activity_source_fact','entry_activity_source_guard',7,'guard_entry_activity_source')),
owner AS (SELECT count(*)=1 AND bool_and(p.prosecdef AND pg_get_userbyid(p.proowner)='trading_migration_admin') healthy
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='trading' AND p.proname='capture_entry_activity_intent' AND p.pronargs=0)
SELECT count(t.oid)=4 AND bool_and(t.tgenabled='A' AND NOT t.tgisinternal
 AND t.tgtype=e.bits AND p.proname=e.fn AND n.nspname='trading')
 AND (SELECT healthy FROM owner) AS healthy
FROM expected e LEFT JOIN pg_trigger t ON t.tgrelid=to_regclass(e.rel) AND t.tgname=e.name
LEFT JOIN pg_proc p ON p.oid=t.tgfoid LEFT JOIN pg_namespace n ON n.oid=p.pronamespace
"""


def _ms(stamp):
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if not isinstance(stamp, datetime) or stamp.tzinfo is None:
        raise ValueError('aware timestamp required')
    return int(stamp.timestamp() * 1000)


def _copy_branch(marker, table, account_lit, *, order_by='t.id', extra=''):
    """构造一条 COPY UNION ALL 分支：(SELECT marker, to_jsonb(t) FROM trading.table ... ORDER BY ...)

    外层括号是 PostgreSQL 语法硬要求——UNION ALL 各分支若含 ORDER BY，必须各自加括号，
    否则顶层 ORDER BY 后接 UNION 会触发语法错误（missing FROM-clause entry for table "t"）。
    """
    return (f"(SELECT {quote(marker)}, to_jsonb(t) FROM trading.{table} t "
            f"WHERE account_id={account_lit}{extra} ORDER BY {order_by})")


def _snapshot_copy_sql(account):
    """单语句 COPY 流式快照，包含 __meta__ 哨兵行携带同语句 observed_at。"""
    account_lit = quote(account)
    facts_kind = " AND kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window')"
    branches = [
        "(SELECT '__meta__', jsonb_build_object('observed_at', clock_timestamp()))",
        _copy_branch('facts', 'entry_activity_source_fact', account_lit, extra=facts_kind),
        _copy_branch('admissions', 'entry_protocol_runtime_admission', account_lit),
        _copy_branch('boots', 'entry_protocol_boot_claim', account_lit, order_by='t.slot_id, t.generation'),
        _copy_branch('events', 'entry_protocol_runtime_event', account_lit),
        _copy_branch('transports', 'entry_protocol_transport_receipt', account_lit, order_by='t.receipt_id'),
    ]
    return 'COPY (' + '\n  UNION ALL\n  '.join(branches) + '\n) TO STDOUT'


def _collect_copy_rows(session, sql, keys, label, *, metadata=None):
    """统一的 COPY stream 结果收集：按 keys 分类 + fail-closed marker 校验。

    用 row.get('observed_at') 避免 __meta__ 行缺字段时抛 KeyError，
    让已有的 None 校验分支正确触发 label + ' missing __meta__ observed_at'。
    """
    rows = {k: [] for k in keys}
    observed_at = None
    have_meta = False
    for marker, row in session.copy_json_stream(sql):
        if marker == '__meta__':
            if have_meta or not isinstance(row, dict):
                raise HostAdapterError(label + ' invalid __meta__')
            have_meta = True
            if metadata is not None:
                metadata.update(row)
            observed_at = row.get('observed_at')
        elif marker in rows:
            rows[marker].append(row)
        else:
            raise HostAdapterError(label + ' unexpected marker: ' + marker)
    if observed_at is None:
        raise HostAdapterError(label + ' missing __meta__ observed_at')
    return observed_at, rows


def _snapshot(session, account, *, prefix_cache_dir=None):
    if prefix_cache_dir is not None:
        from scripts.hrs_entry_protocol_prefix import snapshot
        return snapshot(session, account, prefix_cache_dir, _full_snapshot)
    return _full_snapshot(session, account)


def _full_snapshot(session, account):
    """单语句 COPY 流式快照；返回结构与原 jsonb_build_object 完全一致。"""
    observed_at, rows = _collect_copy_rows(session, _snapshot_copy_sql(account),
        ('facts', 'admissions', 'boots', 'events', 'transports'), 'snapshot')
    return dict(observed_at=observed_at, facts=rows['facts'],
        runtime=dict(admissions=rows['admissions'], boots=rows['boots'],
                     events=rows['events'], transports=rows['transports']))


def _counts_sql(account):
    account = quote(account)
    tables = (('facts', 'entry_activity_source_fact',
        " AND kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window')"),
        ('admissions', 'entry_protocol_runtime_admission', ''),
        ('boots', 'entry_protocol_boot_claim', ''), ('events', 'entry_protocol_runtime_event', ''),
        ('transports', 'entry_protocol_transport_receipt', ''))
    return "/* hrs:input-counts */ SELECT jsonb_build_object(" + ','.join(
        quote(key) + ',(SELECT count(*) FROM trading.' + table + ' WHERE account_id=' + account + extra + ')'
        for key, table, extra in tables) + ')'


def _input_counts(session, account):
    return session.query_json(_counts_sql(account))


def _snapshot_counts(snapshot):
    return dict(facts=len(snapshot['facts']), **{key:len(snapshot['runtime'][key])
        for key in ('admissions','boots','events','transports')})


def _catalog_healthy(session):
    audits = [session.query_json('/* hrs:' + name + '-audit */ SELECT row_to_json(a) FROM (' + sql + ') a')
        for name,sql in (('runtime',RUNTIME_AUDIT_SQL),('capture',CAPTURE_AUDIT_SQL))]
    return all(a.get('healthy') is True for a in audits)


def _deleted_predecessors(boundary):
    """从 boundary payload 提取受控删除容器集合；fail-closed（payload 非 dict / 非 list / 含非 str → 空集）。"""
    if not isinstance(boundary, dict):
        return set()
    payload = boundary.get('payload')
    if not isinstance(payload, dict):
        return set()
    raw = payload.get('deleted_predecessors')
    if not isinstance(raw, list):
        return set()
    if not all(isinstance(x, str) for x in raw):
        return set()
    return set(raw)


def _observation_snapshot_copy_sql(account):
    """单语句 COPY 流式观测快照（Tx1 fence 外），含 __meta__ 哨兵行。"""
    account_lit = quote(account)
    # 只在观察阶段压缩重复存活记录。最大事件时刻足以识别任何停机后的存活，
    # 停机、间断与其他反证全保留。窄列排序后回表，避免将历史 JSON 载荷带入排序。
    branches = [
        f"""(SELECT '__meta__', jsonb_build_object('observed_at', clock_timestamp(),
             'event_count', count(*), 'non_observed', count(*) FILTER (WHERE kind <> 'observed'),
             'observed_groups', count(DISTINCT (slot_id,generation)) FILTER (WHERE kind='observed'))
             FROM trading.entry_protocol_runtime_event WHERE account_id={account_lit})""",
        _copy_branch('facts', 'entry_activity_source_fact', account_lit,
                     extra=" AND kind='capture_boundary'"),
        _copy_branch('admissions', 'entry_protocol_runtime_admission', account_lit),
        _copy_branch('events', 'entry_protocol_runtime_event', account_lit, extra=" AND kind <> 'observed'"),
        f"""(SELECT 'events', to_jsonb(t) FROM trading.entry_protocol_runtime_event t JOIN (
             SELECT DISTINCT ON (slot_id,generation) id FROM trading.entry_protocol_runtime_event
             WHERE account_id={account_lit} AND kind='observed'
             ORDER BY slot_id,generation,event_time DESC,id DESC
             ) latest ON latest.id=t.id WHERE t.account_id={account_lit})""",
    ]
    return 'COPY (' + '\n  UNION ALL\n  '.join(branches) + '\n) TO STDOUT'


def _observation_snapshot(session, account):
    """Single MVCC read outside the fence; Tx1 verifies this immutable prefix."""
    meta = {}
    observed_at, rows = _collect_copy_rows(session, _observation_snapshot_copy_sql(account),
        ('facts', 'admissions', 'events'), 'observation snapshot', metadata=meta)
    events = rows['events']
    groups, identities = set(), set()
    for row in events:
        if (row.get('account_id') != account or type(row.get('id')) is not int
                or row['id'] in identities):
            raise HostAdapterError('invalid observation event identity')
        identities.add(row['id'])
        if row.get('kind') == 'observed':
            groups.add((row['slot_id'], row['generation']))
    if (any(type(meta.get(k)) is not int or meta[k] < 0
            for k in ('event_count', 'non_observed', 'observed_groups'))
            or meta['event_count'] < len(events) or len(groups) != meta['observed_groups']
            or len(events) != meta['non_observed'] + len(groups)
            or (not groups and meta['event_count'] != len(events))):
        raise HostAdapterError('incomplete observation event projection')
    return dict(observed_at=observed_at, facts=rows['facts'], raw_event_count=meta['event_count'],
                runtime=dict(admissions=rows['admissions'], events=events))


def _observation_counts(session, account):
    account = quote(account)
    return session.query_json("/* hrs:observation-counts */ SELECT jsonb_build_object(" + ','.join(
        quote(key) + ',(SELECT count(*) FROM trading.' + table + ' WHERE account_id=' + account + extra + ')'
        for key, table, extra in (('facts', 'entry_activity_source_fact', " AND kind='capture_boundary'"),
            ('admissions', 'entry_protocol_runtime_admission', ''),
            ('events', 'entry_protocol_runtime_event', ''))) + ')')


def _observation_snapshot_counts(snapshot, account):
    return dict(facts=sum(f['account_id'] == account and f['kind'] == 'capture_boundary' for f in snapshot['facts']),
        admissions=sum(row['account_id'] == account for row in snapshot['runtime']['admissions']),
        events=snapshot['raw_event_count'])


def _same_terminal_stop(admission, events, descriptor, *, account, cutoff_ms):
    """Deduplicate a current stop only after validating the full raw history."""
    stop = validated_terminal_stop(admission, events, account_id=account, cutoff_ms=cutoff_ms)
    if stop is None or stop != _ms(descriptor['finished_at']):
        return False
    # Reobserving the same Docker state changes only the observation timestamp.
    # Every other descriptor field, including restart/start/finish, must agree.
    def fingerprint(actual):
        return digest({k:v for k,v in actual.items() if k != 'observed_at'})
    expected = fingerprint(descriptor)
    for event in events:
        if event.get('kind') != 'stopped' or _ms(event['observed_at']) > cutoff_ms:
            continue
        payload = event.get('payload')
        actual = payload.get('runtime_metadata') if isinstance(payload, dict) else None
        if isinstance(actual, dict) and fingerprint(actual) == expected:
            return True
    return False


def _profile(facts, account, boundary_id):
    candidates = [f for f in facts if f['account_id'] == account and f['kind'] == 'capture_boundary'
                  and f['payload'].get('source_version') == VERSION]
    if boundary_id is None:
        if not candidates:
            raise ValueError('profile_missing')
        boundary = max(candidates, key=lambda f: int(f['id']))
    else:
        boundary, = [f for f in candidates if str(f['id']) == str(boundary_id)]
    p = boundary['payload']
    valid = (boundary['created_by'] not in (None, 'trading_user', 'entry_protocol_reviewer')
        and p.get('account_mode') in ('classic_um','portfolio_margin')
        and p['account_id'] == account and p['profile_hash'] == profile_digest(p)
        and set(p['guard_files']) == set(GUARD_FILES) and p.get('reviewed_by')
        and all(re.fullmatch('[a-f0-9]{64}', value) for value in p['guard_files'].values())
        and all(re.fullmatch('[a-f0-9]{64}', p[key]) for key in ('credential_fingerprint','daemon_epoch','installation_baseline_digest'))
        and re.fullmatch('[a-f0-9]{40}', p['release_sha']) and str(UUID(p['host_boot_id'])) == p['host_boot_id'])
    if not valid:
        raise ValueError('profile_invalid')
    _check_rearm_consistency(boundary, facts, account)
    return boundary


def _check_rearm_consistency(boundary, facts, account):
    """新边界自洽：有 predecessor_boundary_id 时校验链绑定与 rearm 证据。

    用全量 facts（不限 source_version）定位 predecessor；链绑定校验 pred_id 必须是更小整数且属于同账户；
    epoch 相同不要求 rearm，epoch 不同必须带完整 rearm 证据（键集合+前任 epoch+参数校验）。
    任一不满足 → profile_invalid（fail-closed）。
    """
    p = boundary['payload']
    pred_id = p.get('predecessor_boundary_id')
    if pred_id is None:
        return                                                  # 首装边界，跳过
    # 自引用 / 环绑定防御：pred_id 必须是正整数且 < 当前边界 id
    try:
        pred_int = int(pred_id)
        cur_int = int(boundary['id'])
    except (TypeError, ValueError):
        raise ValueError('profile_invalid')
    if not (0 < pred_int < cur_int):
        raise ValueError('profile_invalid')
    # 全量 facts 定位 predecessor（跨 source_version 兼容）
    pred = [f for f in facts if f['account_id'] == account and f['kind'] == 'capture_boundary'
            and str(f['id']) == str(pred_id)]
    if len(pred) != 1:
        raise ValueError('profile_invalid')
    pred_p = pred[0]['payload']
    # predecessor_profile_hash 链绑定
    pred_hash = p.get('predecessor_profile_hash')
    if not isinstance(pred_hash, str) or pred_hash != pred_p.get('profile_hash'):
        raise ValueError('profile_invalid')
    # epoch 相同 → 不要求 rearm
    if (p.get('host_boot_id') == pred_p.get('host_boot_id')
            and p.get('daemon_epoch') == pred_p.get('daemon_epoch')):
        return
    # epoch 不同 → rearm 必须是 dict、键集合完备、前任 epoch 完全匹配、参数合法
    rearm = p.get('rearm')
    EXPECTED_REARM_KEYS = {'predecessor_host_boot_id', 'predecessor_daemon_epoch',
                           'authorized_by', 'reason'}
    if not isinstance(rearm, dict) or set(rearm.keys()) != EXPECTED_REARM_KEYS:
        raise ValueError('profile_invalid')
    if (rearm['predecessor_host_boot_id'] != pred_p.get('host_boot_id')
            or rearm['predecessor_daemon_epoch'] != pred_p.get('daemon_epoch')):
        raise ValueError('profile_invalid')
    if not validate_rearm_args(rearm['authorized_by'], rearm['reason']):
        raise ValueError('profile_invalid')


def _event(session, account, admission, kind, now, *, start_ms=None, runtime=None):
    event_time = now
    payload = dict(container_id=admission['container_id'])
    if runtime is not None:
        payload.update(runtime_metadata=runtime)
    if kind == 'stopped':
        if not runtime or runtime['running'] or runtime['restart_disabled'] is not True:
            raise ValueError('stop_not_proven')
        event_time = runtime['finished_at']
        if not _ms(admission['producer_started_at']) <= _ms(event_time) <= _ms(now):
            raise ValueError('stop_time_not_proven')
        payload['restart_disabled'] = True
    if start_ms is not None:
        payload.update(start_ms=start_ms, end_ms=_ms(now))
    body = dict(account_id=account, slot_id=admission['slot_id'], generation=admission['generation'], kind=kind,
                event_time=event_time, payload=payload)
    key = digest(body)
    session.execute('INSERT INTO trading.entry_protocol_runtime_event '
        '(account_id,slot_id,generation,kind,event_time,event_key,payload) VALUES (' +
        ','.join((quote(account),quote(admission['slot_id'])+'::uuid',str(admission['generation']),quote(kind),
                  quote(event_time)+'::timestamptz',quote(key),json_literal(payload))) + ') ON CONFLICT(event_key) DO NOTHING')


def _observe(session, host, snapshot, boundary, account, max_gap):
    p, runtime = boundary['payload'], snapshot['runtime']
    deleted = _deleted_predecessors(boundary)
    now = snapshot['observed_at']
    admissions = runtime['admissions']
    # 每代最大存活时间及全部其他原始事件共同参与终止证明和反证核对。
    by_runtime = {}
    for event in runtime['events']:
        by_runtime.setdefault((str(event.get('slot_id')), event.get('generation')), []).append(event)
    def events_for(a):
        return by_runtime.get((str(a['slot_id']), a['generation']), [])
    def matches(a, d):
        try:
            return (isinstance(d, dict) and d['running'] is True and d['healthy'] is True
                    and d['container_id'] == a['container_id'] and d['slot_id'] == a['slot_id']
                    and d['account_id'] == account and d['credential_fingerprint'] == p['credential_fingerprint']
                    and d['host_boot_id'] == p['host_boot_id'] and d['daemon_epoch'] == p['daemon_epoch']
                    and _ms(d['started_at']) == _ms(a['producer_started_at'])
                    and type(d['restart_count']) is int
                    and d['restart_count'] == a['runtime_metadata']['restart_count']
                    and d['guard_files'] == p['guard_files'])
        except (KeyError, ValueError, TypeError, OverflowError):
            return False

    def continuity(a):
        # 超时但当次身份与健康均合格，才可从该点重新计时。失败至首次恢复仍为负证据。
        valid, failed = _ms(a['admitted_at']), -1
        for event in events_for(a):
            if event['kind'] == 'observed':
                valid = max(valid, _ms(event['event_time']))
            elif event['kind'] == 'continuity_gap':
                at = _ms(event['event_time'])
                body = event.get('payload') or {}
                if (body.get('container_id') == a['container_id'] and body.get('end_ms') == at
                        and matches(a, body.get('runtime_metadata'))):
                    valid = max(valid, at)
                else:
                    failed = max(failed, at)
        return valid, failed >= valid
    try:
        descriptors = host.inspect_runtimes(p, observed_at=now)
    except Exception as error:
        # Diagnostics are independent of the durable fail-closed history. A
        # broken log sink must not prevent recording the original denial.
        try:
            print(json.dumps(source_failure_diagnostic(error), sort_keys=True), file=sys.stderr)
        except Exception:
            pass
        for a in admissions:
            _event(session, account, a, 'source_denied', now, start_ms=continuity(a)[0])
        return 'runtime_source_denied'
    by_id = {d['container_id']: d for d in descriptors}
    if len(by_id) != len(descriptors):
        return 'duplicate_runtime'
    denied = False
    for a in admissions:
        d = by_id.get(a['container_id'])
        # continuity_gap 是瞬态观测缺口，由 gap 判定处理；只有 missing/source_denied
        # 才作为永久负面证据，否则一次缺口会永久阻断后续 observation。
        prior_negative = any(e['slot_id'] == a['slot_id'] and e['generation'] == a['generation']
            and e['kind'] in ('missing', 'source_denied') for e in events_for(a))
        if d is None:
            if validated_terminal_stop(a, events_for(a), account_id=account, cutoff_ms=_ms(now)) is not None \
                    or a['container_id'] in deleted:
                continue
            _event(session, account, a, 'missing', now, start_ms=continuity(a)[0]); denied=True;continue
        if not d['running']:
            if d['restart_disabled']:
                if _same_terminal_stop(a, events_for(a), d, account=account, cutoff_ms=_ms(now)):
                    continue
                _event(session, account, a, 'stopped', now, runtime=d)
            else:
                _event(session, account, a, 'continuity_gap', now, start_ms=continuity(a)[0], runtime=d);denied=True
            continue
        last, unresolved = continuity(a)
        if not matches(a, d) or unresolved or _ms(now) - last > max_gap or prior_negative:
            _event(session, account, a, 'continuity_gap', now, start_ms=last, runtime=d);denied=True
        else:
            _event(session, account, a, 'observed', now, runtime=d)
    for d in descriptors:
        if d['container_id'] in {a['container_id'] for a in admissions}:
            continue
        predecessors = [a for a in admissions if a['slot_id'] == d['slot_id']]
        # Never backfill an unadmitted stopped producer, or admit an unverified host.
        if (not d['running'] or not d['healthy'] or d['restart_count'] != 0
            or d['host_boot_id'] != p['host_boot_id'] or d['daemon_epoch'] != p['daemon_epoch']):
            denied=True;continue
        previous = max(predecessors, key=lambda a: a['generation']) if predecessors else None
        if previous:
            stopped = by_id.get(previous['container_id'])
            if stopped is None:
                finish = validated_terminal_stop(previous, events_for(previous), account_id=account, cutoff_ms=_ms(now))
                if finish is None:
                    # 无 stopped 事件 → 依赖边界 payload 的受控删除证据
                    if (previous['container_id'] not in deleted
                            or _ms(previous['admitted_at']) > _ms(d['started_at'])
                            or int(boundary['id']) <= int(previous['profile_boundary_id'])):
                        denied=True;continue
                elif finish > _ms(d['started_at']):
                    denied=True;continue
            elif (stopped['running'] or not stopped['restart_disabled']
                    or _ms(stopped['finished_at']) > _ms(d['started_at'])):
                denied=True;continue
        generation = previous['generation'] + 1 if previous else 1
        session.execute('INSERT INTO trading.entry_protocol_runtime_admission '
            '(account_id,slot_id,generation,container_id,profile_boundary_id,profile_hash,credential_fingerprint,producer_started_at,runtime_metadata) VALUES (' +
            ','.join((quote(account),quote(d['slot_id'])+'::uuid',str(generation),quote(d['container_id']),str(int(boundary['id'])),
                quote(p['profile_hash']),quote(p['credential_fingerprint']),quote(d['started_at'])+'::timestamptz',json_literal(d))) + ')')
        # Boot claim is a separate committed business action; this scan cannot certify it.
        denied=True
    if not descriptors:
        denied=True
    return 'runtime_continuity_unproven' if denied else None


def _auto_bounds(snapshot, boundary, account, cutoff, *, with_history=False):
    runtime = snapshot['runtime']
    admissions = [a for a in runtime['admissions'] if a['account_id'] == account]
    boots = [b for b in runtime['boots'] if b['account_id'] == account]
    if not admissions or {(a['slot_id'], a['generation']) for a in admissions} != {(b['slot_id'], b['generation']) for b in boots}:
        raise ValueError('committed_boot_required')
    anchor = max([_ms(boundary['observed_at'])] + [_ms(a['admitted_at']) for a in admissions]
        + [_ms(b['claimed_at']) for b in boots]) + 1
    # Old windows are not inputs to a new certificate. Validate only the latest
    # scheduling cursor, without caching authorization or weakening reader checks.
    previous = [fact for fact in snapshot['facts']
        if fact['account_id'] == account and fact['kind'] == 'protocol_window'
        and fact['payload'].get('version') == 'hrs_entry_protocol_v2'
        and str(fact['payload'].get('capture_boundary_id')) == str(boundary['id'])
        and fact['payload'].get('start_ms', -1) >= anchor]
    start = anchor
    if previous:
        start = max(fact['payload']['end_ms'] for fact in previous)
        latest = [fact for fact in previous if fact['payload']['end_ms'] == start]
        if len(latest) != 1 or _certificate.validate_certificate(latest[0], snapshot['facts'], runtime, account) is None:
            raise ValueError('previous_certificate_drift')
    bounds = (start, cutoff - 120000)
    return (*bounds, bool(previous)) if with_history else bounds


def publish(session, host, *, account_id, start_ms=None, end_ms=None, auto=False, boundary_id=None,
            max_observation_gap_ms=120000, clock=lambda: datetime.now(timezone.utc), prefix_cache_dir=None):
    """Observe, snapshot, recompute off-fence, then revalidate before append."""
    blocked = lambda reason: dict(status='BLOCKED_DATA', reason=reason)
    try:
        observed_ms = _ms(clock())
        invalid_interval = ((start_ms is not None or end_ms is not None) if auto else
            (type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms or observed_ms < end_ms + 120000))
        if invalid_interval or type(max_observation_gap_ms) is not int or max_observation_gap_ms <= 0:
            return blocked('invalid_or_unsettled_horizon')
        first = _observation_snapshot(session, account_id)
        expected_observation_counts = _observation_snapshot_counts(first, account_id)
        with session.transaction(account_id, try_lock=True) as fence:
            if fence is False:
                return dict(status='WAITING', reason='account_fence_busy')
            if not _catalog_healthy(session):
                return blocked('catalog_audit_failed')
            if _observation_counts(session, account_id) != expected_observation_counts:
                return dict(status='WAITING', reason='observation_prefix_changed')
            first['observed_at'] = session.query_json(
                "/* hrs:observation-clock */ SELECT jsonb_build_object('observed_at',clock_timestamp())")['observed_at']
            boundary = _profile(first['facts'], account_id, boundary_id)
            denied = _observe(session, host, first, boundary, account_id, max_observation_gap_ms)
        # 后续只需边界记录，及时释放观察阶段的列表。
        del first
        if denied:
            return blocked(denied)
        # Audit under the fence, then read the full MVCC prefix and recompute
        # outside it. Tx3 re-audits immutability and verifies all five row counts.
        with session.transaction(account_id, try_lock=True) as fence:
            if fence is False:
                return dict(status='WAITING', reason='account_fence_busy')
            if not _catalog_healthy(session):
                return blocked('catalog_audit_failed')
        snapshot = (_snapshot(session, account_id) if prefix_cache_dir is None
                    else _snapshot(session, account_id, prefix_cache_dir=prefix_cache_dir))
        expected_counts = _snapshot_counts(snapshot)
        cutoff = min(observed_ms, _ms(snapshot['observed_at']))
        snapshot['runtime']['audit_healthy'] = True
        if auto:
            start_ms, end_ms, has_previous = _auto_bounds(snapshot, boundary, account_id, cutoff, with_history=True)
            if end_ms <= start_ms:
                return dict(status='WAITING', reason='eligible_interval_not_settled', eligible_start_ms=start_ms, settled_end_ms=end_ms)
            if has_previous and end_ms - start_ms < 3600000:
                return dict(status='WAITING', reason='hourly_certificate_interval_pending',
                            eligible_start_ms=start_ms, settled_end_ms=end_ms)
        existing = [fact for fact in snapshot['facts'] if fact.get('account_id') == account_id
            and fact.get('kind') == 'protocol_window' and fact['payload'].get('start_ms') == start_ms
            and fact['payload'].get('end_ms') == end_ms
            and str(fact['payload'].get('capture_boundary_id')) == str(boundary['id'])]
        if existing:
            if len(existing) != 1 or _certificate.validate_certificate(existing[0], snapshot['facts'], snapshot['runtime'], account_id) is None:
                return blocked('conflicting_certificate')
            proof = existing[0]['payload']
        else:
            proof = build_certificate(snapshot['facts'], snapshot['runtime'], account_id=account_id,
                boundary_id=boundary['id'], start_ms=start_ms, end_ms=end_ms, cutoff_ms=cutoff)
        # Audited ALWAYS immutability + equal scoped counts establish identical
        # rows, including every late negative/transport and out-of-order ID commit.
        # Managed input writers hold this account fence through their commits.
        with session.transaction(account_id, try_lock=True) as fence:
            if fence is False:
                return dict(status='WAITING', reason='account_fence_busy')
            if not _catalog_healthy(session):
                return blocked('catalog_audit_failed')
            current_counts = _input_counts(session, account_id)
            if (current_counts != expected_counts
                or any(type(value) is not int or value < 0 for value in current_counts.values())):
                return dict(status='WAITING', reason='certificate_prefix_changed')
            if existing:
                return dict(status='UNCHANGED', source_id=proof['source_id'])
            session.execute('INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES (' +
                quote(account_id) + ",'protocol_window'," + json_literal(proof) + ')')
        return dict(status='PUBLISHED', source_id=proof['source_id'], start_ms=start_ms, end_ms=end_ms, cutoff_ms=cutoff)
    except CopyLimitError:
        return blocked('snapshot_input_limit_exceeded')
    except Exception:
        return blocked('publisher_inputs_or_storage_unproven')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account', default='default')
    parser.add_argument('--start-ms', type=int)
    parser.add_argument('--end-ms', type=int)
    parser.add_argument('--auto', action='store_true', help='Observe every 60 seconds; emit the first settled interval immediately, then accumulated hourly intervals')
    parser.add_argument('--boundary-id', type=int)
    parser.add_argument('--admin', default='trading_migration_admin')
    parser.add_argument('--database', default='trading_platform')
    parser.add_argument('--max-observation-gap-ms', type=int, default=120000)
    parser.add_argument('--prefix-cache-dir', type=Path, help='已预置的私有目录，增量传输完整证书输入')
    args = parser.parse_args(argv)
    if (args.auto and (args.start_ms is not None or args.end_ms is not None)) or (not args.auto and (args.start_ms is None or args.end_ms is None)):
        parser.error('choose --auto or both --start-ms and --end-ms')
    try:
        with PsqlSession(admin=args.admin,database=args.database) as session:
            result=publish(session,DockerHost(),account_id=args.account,start_ms=args.start_ms,end_ms=args.end_ms,
                auto=args.auto,boundary_id=args.boundary_id,max_observation_gap_ms=args.max_observation_gap_ms,
                prefix_cache_dir=args.prefix_cache_dir)
    except Exception:
        result=dict(status='BLOCKED_DATA',reason='host_session_unavailable')
    print(json.dumps(result,sort_keys=True))
    return 0 if result['status'] in ('PUBLISHED','UNCHANGED','WAITING') else 2


if __name__ == '__main__':
    raise SystemExit(main())
