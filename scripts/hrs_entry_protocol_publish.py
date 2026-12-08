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
from scripts.hrs_entry_protocol_host import (DockerHost, PsqlSession, HostAdapterError,
    quote, json_literal, source_failure_diagnostic)
from strategies.hrs.entry_protocol_contract import GUARD_FILES, VERSION, RUNTIME_AUDIT_SQL, digest, profile_digest, normalize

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


def _snapshot(session, account):
    account = quote(account)
    def rows(table, order):
        relevant = " AND kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window')" if table == 'entry_activity_source_fact' else ''
        return "(SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY " + order + "),'[]'::jsonb) FROM trading." + table + ' t WHERE account_id=' + account + relevant + ')'
    return session.query_json("/* hrs:snapshot */ SELECT jsonb_build_object('observed_at',clock_timestamp(),'facts'," +
        rows('entry_activity_source_fact', 't.id') + ",'runtime',jsonb_build_object(" +
        ','.join(quote(k) + ',' + rows('entry_protocol_' + table, order) for k, table, order in (
            ('admissions','runtime_admission','t.id'), ('boots','boot_claim','t.slot_id,t.generation'),
            ('events','runtime_event','t.id'), ('transports','transport_receipt','t.receipt_id'))) + '))')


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


def _observation_snapshot(session, account):
    """Single MVCC read outside the fence; Tx1 verifies this immutable prefix."""
    account = quote(account)
    def rows(table, extra=''):
        return ("(SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.id),'[]'::jsonb) "
                'FROM trading.' + table + ' t WHERE account_id=' + account + extra + ')')
    return session.query_json("/* hrs:observation-snapshot */ SELECT jsonb_build_object("
        "'observed_at',clock_timestamp(),'facts'," + rows('entry_activity_source_fact', " AND kind='capture_boundary'") +
        ",'runtime',jsonb_build_object('admissions'," + rows('entry_protocol_runtime_admission') +
        ",'events'," + rows('entry_protocol_runtime_event') + '))')


def _observation_counts(session, account):
    account = quote(account)
    return session.query_json("/* hrs:observation-counts */ SELECT jsonb_build_object(" + ','.join(
        quote(key) + ',(SELECT count(*) FROM trading.' + table + ' WHERE account_id=' + account + extra + ')'
        for key, table, extra in (('facts', 'entry_activity_source_fact', " AND kind='capture_boundary'"),
            ('admissions', 'entry_protocol_runtime_admission', ''),
            ('events', 'entry_protocol_runtime_event', ''))) + ')')


def _observation_snapshot_counts(snapshot, account):
    return dict(facts=sum(f['account_id'] == account and f['kind'] == 'capture_boundary' for f in snapshot['facts']),
        **{key:sum(row['account_id'] == account for row in snapshot['runtime'][key])
           for key in ('admissions', 'events')})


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
    return boundary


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
    now = snapshot['observed_at']
    admissions = runtime['admissions']
    # Group rather than repeatedly scanning the full history. Every raw row is
    # retained for strict stop validation and contrary live evidence checks.
    by_runtime = {}
    for event in runtime['events']:
        by_runtime.setdefault((str(event.get('slot_id')), event.get('generation')), []).append(event)
    def events_for(a):
        return by_runtime.get((str(a['slot_id']), a['generation']), [])
    def last_seen(a):
        times = [_ms(a['admitted_at'])] + [_ms(e['event_time']) for e in events_for(a)
            if e['slot_id'] == a['slot_id'] and e['generation'] == a['generation'] and e['kind'] == 'observed']
        return max(times)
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
            _event(session, account, a, 'source_denied', now, start_ms=last_seen(a))
        return 'runtime_source_denied'
    by_id = {d['container_id']: d for d in descriptors}
    if len(by_id) != len(descriptors):
        return 'duplicate_runtime'
    denied = False
    for a in admissions:
        d = by_id.get(a['container_id'])
        prior_negative = any(e['slot_id'] == a['slot_id'] and e['generation'] == a['generation']
            and e['kind'] in ('missing','source_denied','continuity_gap') for e in events_for(a))
        if d is None:
            if validated_terminal_stop(a, events_for(a), account_id=account, cutoff_ms=_ms(now)) is not None:
                continue
            _event(session, account, a, 'missing', now, start_ms=last_seen(a)); denied=True;continue
        if not d['running']:
            if d['restart_disabled']:
                if _same_terminal_stop(a, events_for(a), d, account=account, cutoff_ms=_ms(now)):
                    continue
                _event(session, account, a, 'stopped', now, runtime=d)
            else:
                _event(session, account, a, 'continuity_gap', now, start_ms=last_seen(a), runtime=d);denied=True
            continue
        metadata = a['runtime_metadata']
        changed = (d['slot_id'] != a['slot_id'] or d['account_id'] != account
            or d['credential_fingerprint'] != p['credential_fingerprint']
            or d['host_boot_id'] != p['host_boot_id'] or d['daemon_epoch'] != p['daemon_epoch']
            or _ms(d['started_at']) != _ms(a['producer_started_at']) or d['restart_count'] != metadata.get('restart_count')
            or not d['healthy'] or d['guard_files'] != p['guard_files'])
        gap = _ms(now) - last_seen(a) > max_gap
        if changed or gap or prior_negative:
            _event(session, account, a, 'continuity_gap', now, start_ms=last_seen(a), runtime=d);denied=True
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
                if finish is None or finish > _ms(d['started_at']):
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
            max_observation_gap_ms=120000, clock=lambda: datetime.now(timezone.utc)):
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
        if denied:
            return blocked(denied)
        # Audit under the fence, then read the full MVCC prefix and recompute
        # outside it. Tx3 re-audits immutability and verifies all five row counts.
        with session.transaction(account_id, try_lock=True) as fence:
            if fence is False:
                return dict(status='WAITING', reason='account_fence_busy')
            if not _catalog_healthy(session):
                return blocked('catalog_audit_failed')
        snapshot = _snapshot(session, account_id)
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
    args = parser.parse_args(argv)
    if (args.auto and (args.start_ms is not None or args.end_ms is not None)) or (not args.auto and (args.start_ms is None or args.end_ms is None)):
        parser.error('choose --auto or both --start-ms and --end-ms')
    try:
        with PsqlSession(admin=args.admin,database=args.database) as session:
            result=publish(session,DockerHost(),account_id=args.account,start_ms=args.start_ms,end_ms=args.end_ms,
                auto=args.auto,boundary_id=args.boundary_id,max_observation_gap_ms=args.max_observation_gap_ms)
    except Exception:
        result=dict(status='BLOCKED_DATA',reason='host_session_unavailable')
    print(json.dumps(result,sort_keys=True))
    return 0 if result['status'] in ('PUBLISHED','UNCHANGED','WAITING') else 2


if __name__ == '__main__':
    raise SystemExit(main())
