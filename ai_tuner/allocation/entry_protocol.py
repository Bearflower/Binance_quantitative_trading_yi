"""Independent fail-closed recomputation of managed HRS protocol certificates.

Transport receipts authorize a pre-HTTP attempt; they never establish execution.
The managed-host admission discipline is the explicit trust boundary.
"""
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import re
from uuid import UUID
from strategies.hrs.entry_protocol_contract import (
    CERT_VERSION, VERSION, GUARD_FILES, digest, normalize, profile_digest,
)

REVIEWER = 'entry_protocol_reviewer'


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _ms(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(isinstance(value, datetime) and value.tzinfo is not None, 'aware timestamp required')
    return int(value.timestamp() * 1000)


def _hex(value, size=64):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % size, value) is not None


def _uuid(value):
    return str(UUID(str(value)))


def _prefix(rows, account, time_key, cutoff, identity):
    result, seen = [], set()
    for original in rows:
        row = normalize(dict(original))
        if row.get('account_id') != account:
            continue
        key = tuple(str(row[k]) for k in identity)
        _require(key not in seen, 'duplicate immutable identity')
        seen.add(key)
        if _ms(row[time_key]) <= cutoff:
            result.append(row)
    return sorted(result, key=lambda row: tuple(str(row[k]) for k in identity))


def _event_prefix(rows, account, cutoff):
    """仅保留停机记录、每代末次存活时间和摘要所需的原行引用。

    后续仍逐行核对全部反证。时间窗外身份同样参与去重，不能提前过滤。
    """
    _require(iter(rows) is not rows, 'runtime events must be replayable')
    stopped, observed, selected, seen = [], {}, [], set()
    for original in rows:
        row = normalize(dict(original))
        if row.get('account_id') != account:
            continue
        identity = str(row['event_key'])
        _require(identity not in seen, 'duplicate immutable identity')
        seen.add(identity)
        if _ms(row['observed_at']) > cutoff:
            continue
        selected.append((identity, original))
        if row.get('kind') == 'stopped':
            stopped.append(row)
        elif row.get('kind') == 'observed':
            key = (row.get('slot_id'), row.get('generation'))
            stamp = _ms(row['event_time'])
            if key not in observed or observed[key] < stamp:
                observed[key] = stamp
    selected.sort(key=lambda pair: pair[0])
    # 旧版前缀和摘要各规范化一次，按原有次序逐条重现这两次转换。
    return stopped, observed, (normalize(dict(original)) for _, original in selected)


def _events_by_runtime(rows, account, admissions):
    """Group raw event references once, including ALL post-cutoff evidence."""
    keys = {(row['slot_id'], row['generation']) for row in admissions}
    if len(keys) == 1:
        # The stop checks already filter their input. No extra list for one runtime.
        return {next(iter(keys)): rows}
    grouped = {key: [] for key in keys}
    for row in rows:
        if row.get('account_id') != account:
            continue
        key = (str(row.get('slot_id')), row.get('generation'))
        try:
            bucket = grouped.get(key)
        except TypeError:
            # Malformed unhashable generation cannot equal an admitted integer.
            # The separate global validation loop still checks this event.
            continue
        if bucket is not None:
            bucket.append(row)
    return grouped


def _validated_profile(boundary, account_id, start_ms):
    profile = boundary['payload']
    _require(boundary.get('created_by') not in (None, 'trading_user', REVIEWER)
             and _ms(boundary['observed_at']) < start_ms, 'privileged prospective anchor required')
    _require(profile.get('source_version') == VERSION and profile.get('account_id') == account_id
             and profile.get('account_mode') in ('classic_um','portfolio_margin')
             and _hex(profile.get('credential_fingerprint'))
             and profile.get('reviewed_by') and _hex(profile.get('release_sha'), 40)
             and _hex(profile.get('installation_baseline_digest'))
             and _hex(profile.get('daemon_epoch')) and _uuid(profile.get('host_boot_id'))
             and isinstance(profile.get('guard_files'), dict)
             and set(profile['guard_files']) == set(GUARD_FILES)
             and all(_hex(v) for v in profile['guard_files'].values())
             and profile.get('profile_hash') == profile_digest(profile), 'invalid enforced profile')
    return profile




def _contrary_live_after_stop(admission, events, *, account_id, stop_ms):
    """Raw contrary evidence defeats both strong and legacy stop eligibility."""
    for original in events:
        if (original.get('account_id') != account_id or str(original.get('slot_id')) != admission['slot_id']
                or original.get('generation') != admission['generation']):
            continue
        if _ms(normalize(original['event_time'], 'event_time')) <= stop_ms:
            continue
        payload = original.get('payload') or {}
        if not isinstance(payload, dict):
            payload = normalize(payload, 'payload')
        _require(isinstance(payload, dict), 'invalid lifecycle payload')
        actual = payload.get('runtime_metadata') or {}
        if not isinstance(actual, dict):
            actual = normalize(actual, 'runtime_metadata')
        _require(isinstance(actual, dict), 'invalid runtime metadata')
        if original.get('kind') == 'observed' or actual.get('running') is True:
            return True
    return False


def validated_terminal_stop(admission, events, *, account_id, cutoff_ms):
    """Prove that a deleted producer cannot extend uncertainty past its stop.

    A bare stopped declaration remains insufficient for this stronger use. The
    immutable reviewer fact must retain the actual Docker identity and stopped
    metadata matched to its admission, committed by the requested cutoff.
    """
    try:
        a = normalize(dict(admission))
        initial = a.get('runtime_metadata') or {}
        if (a.get('account_id') != account_id or a.get('created_by') != REVIEWER
                or not _hex(a.get('container_id')) or type(a.get('generation')) is not int
                or a['generation'] <= 0 or not _hex(a.get('credential_fingerprint'))):
            return None
        _uuid(a['slot_id'])
        if (any(initial.get(k) != a.get(k) for k in
                ('container_id', 'account_id', 'slot_id', 'credential_fingerprint'))
                or _ms(initial['started_at']) != _ms(a['producer_started_at'])):
            return None
        _uuid(initial['host_boot_id'])
        if not _hex(initial.get('daemon_epoch')):
            return None
        stops = []
        for original in events:
            # Avoid decoding unrelated, potentially large negative payloads.
            if (original.get('account_id') != account_id or str(original.get('slot_id')) != a['slot_id']
                    or original.get('generation') != a['generation']
                    or original.get('kind') != 'stopped'):
                continue
            e = normalize(dict(original))
            observed, at = _ms(e['observed_at']), _ms(e['event_time'])
            if observed > cutoff_ms:
                continue
            if (e.get('created_by') != REVIEWER or type(e.get('generation')) is not int
                    or not _hex(e.get('event_key')) or observed < at):
                return None
            payload = e.get('payload') or {}
            actual = payload.get('runtime_metadata') or {}
            if (payload.get('container_id') != a['container_id'] or payload.get('restart_disabled') is not True
                    or actual.get('running') is not False or actual.get('restart_disabled') is not True
                    or actual.get('container_id') != a['container_id'] or actual.get('account_id') != account_id
                    or actual.get('slot_id') != a['slot_id']
                    or actual.get('credential_fingerprint') != a['credential_fingerprint']
                    or actual.get('host_boot_id') != initial.get('host_boot_id')
                    or actual.get('daemon_epoch') != initial.get('daemon_epoch')
                    or _ms(actual['started_at']) != _ms(a['producer_started_at'])
                    or _ms(actual['finished_at']) != at
                    or not _ms(a['producer_started_at']) <= _ms(a['admitted_at']) <= at <= observed):
                return None
            stops.append(at)
        if not stops:
            return None
        stop = min(stops)
        if _contrary_live_after_stop(a, events, account_id=account_id, stop_ms=stop):
            return None
        return stop
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return None


def _runtime_digest(admissions, boots, events):
    """Hash the same sorted JSON object as contract.digest, one row at a time."""
    result = hashlib.sha256()
    result.update(b'{')
    for key, rows in (('admissions', admissions), ('boots', boots), ('events', events)):
        if key != 'admissions':
            result.update(b',')
        result.update(b'"' + key.encode('ascii') + b'":[')
        for index, row in enumerate(rows):
            if index:
                result.update(b',')
            result.update(json.dumps(normalize(row), sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode())
        result.update(b']')
    result.update(b'}')
    return result.hexdigest()


def _protocol_inputs(facts):
    # A collision with an unrelated fact also invalidates the entire proof.
    selected, seen = [], set()
    duplicate = False
    for original in facts:
        fact = dict(original)
        key = (fact.get('account_id'), str(fact.get('id')))
        if key in seen:
            duplicate = True
        seen.add(key)
        if fact.get('kind') in ('capture_boundary', 'intent', 'legacy_intent', 'intent_state'):
            selected.append(fact)
    _require(not duplicate, 'duplicate source identity')
    return [normalize(fact) for fact in selected]


def build_certificate(facts, runtime_evidence, *, account_id, boundary_id, start_ms,
                      end_ms, cutoff_ms, reviewed_by='host-entry-protocol-reviewer-v2'):
    _require(all(type(v) is int for v in (start_ms, end_ms, cutoff_ms))
             and 0 <= start_ms < end_ms and cutoff_ms >= end_ms + 120000, 'invalid horizon')
    _require(isinstance(reviewed_by, str) and reviewed_by.strip(), 'reviewer required')
    facts = _protocol_inputs(facts)
    anchors = [f for f in facts if f.get('account_id') == account_id
               and str(f.get('id')) == str(boundary_id) and f.get('kind') == 'capture_boundary']
    _require(len(anchors) == 1, 'profile anchor missing')
    boundary = anchors[0]
    profile = _validated_profile(boundary, account_id, start_ms)
    intents = []
    clients = set()
    for fact in facts:
        if fact.get('account_id') != account_id or fact.get('kind') not in ('intent', 'legacy_intent'):
            continue
        payload = fact['payload']
        if payload.get('strategy_id') != 'hrs' or _ms(fact['observed_at']) > cutoff_ms:
            continue
        _require(payload.get('account_id') == account_id and payload.get('client_order_id')
                 and isinstance(payload.get('symbol'), str) and payload['symbol'].strip()
                 and fact.get('created_by') not in (None, 'trading_user', REVIEWER)
                 and Decimal(payload.get('quantity', '0')) > 0, 'invalid intent identity')
        client = payload['client_order_id']
        _require(client not in clients, 'duplicate intent identity')
        clients.add(client)
        intents.append(fact)
    intents.sort(key=lambda f: int(f['id']))
    evidence = runtime_evidence or {}
    _require(evidence.get('audit_healthy') is True, 'runtime immutability audit missing or failed')
    admissions = _prefix(evidence.get('admissions', []), account_id, 'admitted_at', cutoff_ms, ('slot_id', 'generation'))
    boots = _prefix(evidence.get('boots', []), account_id, 'claimed_at', cutoff_ms, ('slot_id', 'generation'))
    stopped, observed, event_rows = _event_prefix(evidence.get('events', []), account_id, cutoff_ms)
    transports = _prefix(evidence.get('transports', []), account_id, 'admitted_at', cutoff_ms, ('receipt_id',))
    _require(admissions and boots, 'admission and exclusive boot required')
    by_runtime, runtime_profiles, retired_stops = {}, {}, {}
    boundaries = {str(f['id']): f for f in facts if f.get('account_id') == account_id and f.get('kind') == 'capture_boundary'}
    for row in admissions:
        key = (_uuid(row['slot_id']), row['generation'])
        own_boundary = boundaries.get(str(row.get('profile_boundary_id')))
        _require(own_boundary is not None, 'runtime profile anchor missing')
        own_profile = _validated_profile(own_boundary, account_id, start_ms)
        if str(row.get('profile_boundary_id')) != str(boundary_id):
            stops = [e for e in stopped if e.get('slot_id') == key[0] and e.get('generation') == key[1]
                     and e.get('kind') == 'stopped' and e.get('created_by') == REVIEWER
                     and (e.get('payload') or {}).get('restart_disabled') is True
                     and _ms(row['admitted_at']) <= _ms(e['event_time']) <= _ms(boundary['observed_at'])
                     and _ms(e['observed_at']) <= _ms(boundary['observed_at'])]
            deleted = profile.get('deleted_predecessors')
            deleted_hit = isinstance(deleted, list) and row.get('container_id') in deleted
            _require((stops or deleted_hit) and _ms(own_boundary['observed_at']) < _ms(boundary['observed_at']),
                     'old runtime not retired before new profile')
            if stops:
                retired_stops[key] = min(_ms(e['event_time']) for e in stops)
        _require(type(row['generation']) is int and row['generation'] > 0
                 and row.get('created_by') == REVIEWER and _hex(row.get('container_id'))
                 and row.get('profile_hash') == own_profile['profile_hash']
                 and row.get('credential_fingerprint') == own_profile['credential_fingerprint']
                 and _ms(row['producer_started_at']) <= _ms(row['admitted_at']), 'unreviewed runtime')
        by_runtime[key] = row
        runtime_profiles[key] = own_profile
    lifecycle = _events_by_runtime(evidence.get('events', []), account_id, by_runtime.values())
    terminal_stops = {}
    for key, admitted in by_runtime.items():
        stop = validated_terminal_stop(
            admitted, lifecycle[admitted['slot_id'], admitted['generation']],
            account_id=account_id, cutoff_ms=cutoff_ms)
        if stop is not None:
            terminal_stops[key] = stop
            retired_stops[key] = min(retired_stops.get(key, stop), stop)
    _require(any(str(r.get('profile_boundary_id')) == str(boundary_id) for r in admissions),
             'current reviewed runtime missing')
    by_boot = {}
    for row in boots:
        key = (_uuid(row['slot_id']), row['generation'])
        _uuid(row['boot_id'])
        _require(key in by_runtime and row.get('created_by') == 'trading_user'
                 and row.get('credential_fingerprint') == runtime_profiles[key]['credential_fingerprint']
                 and _ms(row['claimed_at']) >= _ms(by_runtime[key]['admitted_at'])
                 and (key not in retired_stops or _ms(row['claimed_at']) <= retired_stops[key]), 'invalid boot')
        by_boot[key] = row
    _require(set(by_runtime) == set(by_boot), 'unclaimed runtime')
    # Negative evidence remains authoritative even when discovered after the committed cutoff.
    for original in evidence.get('events', []):
        row = normalize(dict(original))
        if row.get('account_id') != account_id:
            continue
        learned_later = _ms(row['observed_at']) > cutoff_ms
        if learned_later and row.get('kind') == 'observed':
            continue
        _require(row.get('created_by') == REVIEWER and _hex(row.get('event_key'))
                 and row.get('kind') in ('observed', 'stopped', 'missing', 'source_denied', 'continuity_gap'),
                 'invalid lifecycle event')
        at = _ms(row['event_time'])
        _require(_ms(row['observed_at']) >= at, 'future lifecycle event')
        if row['kind'] in ('missing', 'source_denied', 'continuity_gap'):
            payload = row.get('payload') or {}
            left = payload.get('start_ms', at)
            right = payload.get('end_ms', max(cutoff_ms, at))
            _require(type(left) is int and type(right) is int and 0 <= left <= right, 'invalid gap')
            # Preserve the original immutable interval; only its effective
            # uncertainty horizon ends at a separately proven terminal stop.
            key = (row.get('slot_id'), row.get('generation'))
            if key in terminal_stops:
                right = min(right, terminal_stops[key])
            _require(right < start_ms or left >= end_ms, 'runtime continuity lost')
            # A later generation is not part of this committed runtime prefix.
            # Only a well-formed reviewer interval proven wholly outside this
            # certificate may be ignored before checking prefix membership.
            if learned_later:
                continue
        if row['kind'] == 'stopped':
            _require(not start_ms <= at < end_ms, 'runtime stopped within interval')
            if learned_later:
                continue
        key = (row.get('slot_id'), row.get('generation'))
        _require(key in by_runtime, 'unknown lifecycle runtime')
        _require(row['kind'] != 'observed' or key not in retired_stops or at <= retired_stops[key],
                 'retired runtime observed alive')
    for key, row in by_runtime.items():
        # 受控删除证据：容器已不存在，不可能再产生终止观测
        deleted_evidence = (isinstance(profile.get('deleted_predecessors'), list)
                            and row['container_id'] in profile['deleted_predecessors'])
        stop_times = [_ms(e['event_time']) for e in stopped
                      if e['kind'] == 'stopped' and e['slot_id'] == key[0]
                      and e['generation'] == key[1] and _ms(e['event_time']) < start_ms
                      and (e.get('payload') or {}).get('restart_disabled') is True]
        stopped_before = bool(stop_times)
        if stopped_before:
            # Do not let legacy stopped_before eligibility restore permission
            # after stronger terminal proof was defeated by later live evidence.
            _require(not _contrary_live_after_stop(row, lifecycle[row['slot_id'], row['generation']],
                         account_id=account_id, stop_ms=min(stop_times)), 'retired runtime observed alive')
        _require(stopped_before or deleted_evidence
                 or (key in observed and observed[key] >= end_ms), 'terminal runtime observation missing')
        predecessors = [r for k, r in by_runtime.items() if k[0] == key[0] and k[1] < key[1]]
        if predecessors:
            predecessor = max(predecessors, key=lambda r: r['generation'])
            # 同一受控删除证据同样可证明旧 generation 已终止
            rearm_deleted = profile.get('deleted_predecessors')
            _require(any(e['kind'] == 'stopped' and e['slot_id'] == key[0]
                         and e['generation'] == predecessor['generation']
                         and (e.get('payload') or {}).get('restart_disabled') is True
                         and _ms(e['event_time']) <= _ms(row['admitted_at']) for e in stopped)
                     or (isinstance(rearm_deleted, list) and predecessor['container_id'] in rearm_deleted),
                     'unsafe rearm')
        _require(_ms(row['admitted_at']) <= start_ms and _ms(by_boot[key]['claimed_at']) <= start_ms,
                 'runtime not eligible at interval start')
    intent_by_id = {str(f['id']): f for f in facts
                    if f.get('account_id') == account_id and f.get('kind') in ('intent', 'intent_state')
                    and f['payload'].get('strategy_id') == 'hrs'
                    and _ms(f['observed_at']) <= cutoff_ms}
    transport_clients = set()
    for row in transports:
        key = (row.get('slot_id'), row.get('generation'))
        fact = intent_by_id.get(str(row.get('intent_fact_id')))
        _require(fact and key in by_boot and row.get('boot_id') == by_boot[key]['boot_id']
                 and row.get('profile_hash') == runtime_profiles[key]['profile_hash']
                 and (key not in retired_stops or _ms(row['admitted_at']) <= retired_stops[key])
                 and row.get('created_by') == 'trading_user'
                 and row.get('client_order_id') not in transport_clients
                 and _ms(row['admitted_at']) >= max(_ms(fact['observed_at']), _ms(by_boot[key]['claimed_at'])), 'invalid transport attribution')
        p = fact['payload']
        _require(fact.get('created_by') not in (None, 'trading_user', REVIEWER)
                 and p.get('state') == 'submitting' and p.get('client_order_id') in clients,
                 'transport requires committed submitting intent')
        geometry = p.get('geometry') or {}
        side = str(geometry.get('entry_side') or '').upper()
        side = {'LONG': 'BUY', 'SHORT': 'SELL'}.get(side, side)
        _require(row.get('client_order_id') == p['client_order_id'] and row.get('symbol') == p['symbol']
                 and row.get('quantity') == p.get('quantity') and row.get('side') == side
                 and geometry.get('entry_protocol_slot') == row.get('slot_id')
                 and geometry.get('entry_protocol_version') == VERSION
                 and row.get('order_type') in ('MARKET', 'LIMIT')
                 and (row['order_type'] != 'LIMIT' or row.get('limit_price') == p.get('price')), 'transport intent mismatch')
        transport_clients.add(row['client_order_id'])
    body = dict(version=CERT_VERSION, account_id=account_id, strategy_ids=['hrs'], capture_boundary_id=boundary_id,
                profile_hash=profile['profile_hash'], baseline_digest=profile['installation_baseline_digest'],
                trust_scope='managed_hrs_runtime_admission_v2', symbol_scope='captured_intent_prefix',
                start_ms=start_ms, end_ms=end_ms, cutoff_ms=cutoff_ms, horizon_method='account_advisory_7183',
                reviewed_by=reviewed_by, all_entry_paths_before_submit=True, symbol_universe_complete=True,
                symbols=sorted({f['payload']['symbol'] for f in intents}), intent_count=len(intents),
                intent_sha256=digest(intents), runtime_sha256=_runtime_digest(admissions, boots, event_rows),
                transport_count=len(transports), transport_sha256=digest(transports))
    return dict(body, source_id='entry-protocol-v2:sha256:' + digest(body))


def validate_certificate(fact, facts, runtime_evidence, account_id):
    try:
        fact = normalize(dict(fact))
        proof = fact['payload']
        _require(fact.get('account_id') == account_id and fact.get('kind') == 'protocol_window'
                 and fact.get('created_by') == REVIEWER and proof.get('version') == CERT_VERSION
                 and proof.get('cutoff_ms') <= _ms(fact['observed_at']), 'untrusted certificate')
        expected = build_certificate(facts, runtime_evidence, account_id=account_id,
                                     boundary_id=proof['capture_boundary_id'], start_ms=proof['start_ms'],
                                     end_ms=proof['end_ms'], cutoff_ms=proof['cutoff_ms'], reviewed_by=proof['reviewed_by'])
        _require(proof == expected, 'certificate drift')
        return proof
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None
