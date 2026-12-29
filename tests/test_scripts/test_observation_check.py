"""合成离线输入，只证明校验器行为。"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import subprocess
import sys

import pytest

from scripts.ops import observation_check as obs
from scripts.ops import resource_baseline as resource

HOUR = 3_600_000
ORIGIN = datetime(2026, 12, 1, tzinfo=timezone.utc)
START = int(ORIGIN.timestamp() * 1000)
END = START + 168 * HOUR
CID = 'a' * 64


def report(hours, finish):
    count = hours * 60 + 1
    return dict(schema_version=1, scope='raw_classic_observation_sampling_only', status='pass',
                financial_evidence_verified=False, account_identities=[['private', 'c' * 64]],
                minimum_hours=hours, requested_duration_hours=hours, observed_span_hours=hours,
                first_observed_ms=finish - hours * HOUR, last_observed_ms=finish,
                start_ms=finish - hours * HOUR, end_ms=finish, generated_at_ms=finish,
                v1_sample_count=count, v2_sample_count=0, valid_sample_count=count,
                distinct_observation_times=count, invalid_sample_count=0, invalid_samples=[],
                failure_reasons=[], insufficient_reasons=[], gaps_over_300_seconds=[],
                intervals=dict(count=count + 1, p99_seconds=60, observed_p99_seconds=60,
                               maximum_seconds=60, percentile_method='nearest_rank_including_boundaries'))


def ok(value):
    return dict(status='ok', value=value)


def snapshot(t):
    disk = dict(identity=[1, 2], available_bytes=10**10 - t, free_bytes=10**10, available_inodes=50000)
    host = dict(cpu=ok(dict(ticks=[t, 0, 0, t, 0, 0, 0, 0])),
                memory=ok(dict(available_bytes=1234, swap_used_bytes=100)),
                swap_pages=ok({'in': 1, 'out': 0}))
    group = dict(version=2, cpu_usage_ns=t, memory_current_bytes=1000, oom_kill=0, oom=0)
    container = dict(id=CID, pid=20, process_start_ticks=100, started_at='private_start',
                     restart_count=1, oom_killed=False, cgroup=ok(group))
    return dict(boot_id='private_boot', cpu_count=2, host=host, mounts={'/': ok(disk)},
                containers=ok({CID: container}), failures=[], complete=True, observed_monotonic=t)


def sample(index):
    end = ORIGIN + timedelta(hours=index)
    t = index * 3600 + 10
    return dict(schema_version=1, kind='sample', started_at=(end - timedelta(seconds=2)).isoformat(),
                ended_at=end.isoformat(), start_monotonic=t - 2, end_monotonic=t, elapsed_seconds=2,
                first=snapshot(t - 2), last=snapshot(t), failures=[], complete=True)


@pytest.fixture
def bundle(tmp_path):
    events = [dict(kind=kind, status='completed', receipt_sha256=f'{i:064x}',
                   observed_at=(ORIGIN + timedelta(days=i % 7)).isoformat())
              for i, kind in enumerate(['morning'] * 7 + ['maintenance', 'archive'])]
    log = dict(schema_version=1, cutover_ms=START - 48 * HOUR, shadow_comparisons=5000,
               shadow_writes=0, shadow_mismatches=0, events=events)
    before = report(24, START - 48 * HOUR)
    after = report(48, START)
    samples = [sample(i) for i in range(169)]
    paths = [tmp_path / ('private_' + key) for key in ('before', 'after', 'resources', 'log')]

    def write():
        for path, doc, key in zip(paths[:2], (before, after), ('shadow_sha256', 'cutover_sha256')):
            data = json.dumps(doc).encode()
            log[key] = hashlib.sha256(data).hexdigest()
            path.write_bytes(data)
        paths[2].write_text(''.join(json.dumps(row) + '\n' for row in samples))
        log['resources_sha256'] = hashlib.sha256(paths[2].read_bytes()).hexdigest()
        paths[3].write_text(json.dumps(log))
        return paths

    return before, after, samples, log, write


def check(paths, expected=None, now=END):
    result = obs.check(*paths, now_ms=now)
    assert result['production_verified'] is result['trading_may_resume'] is result['writers_may_stop'] is False
    assert 'private' not in json.dumps(result)
    assert result['consistent'] is (expected is None)
    assert result['blockers'] == ([] if expected is None else [expected])
    return result


def test_summary_and_freshness(bundle):
    paths = bundle[-1]()
    summary = check(paths, now=END + 120_000)['resources']
    assert summary['samples'] == 169 and summary['hours'] == 168
    assert summary['available_bytes_delta'] == -604800 and summary['peak_busy_percent'] == 50
    for now in (END - 1, END + 120_001):
        check(paths, 'resource_stale', now)
    bundle[0]['generated_at_ms'] += 120_001
    check(bundle[-1](), 'report_stale')
    bundle[0]['generated_at_ms'] = END
    check(bundle[-1]())


@pytest.mark.parametrize('change,reason', [
    (lambda b, a, s, r: a.update(status='insufficient'), 'sampling_status'),
    (lambda b, a, s, r: b.update(financial_evidence_verified=True), 'sampling_status'),
    (lambda b, a, s, r: b.update(observed_span_hours=23.99), 'sampling_time'),
    (lambda b, a, s, r: a.update(generated_at_ms=END + 1), 'report_stale'),
    (lambda b, a, s, r: a.update(account_identities=[]), 'sampling_identity'),
    (lambda b, a, s, r: a['account_identities'][0].__setitem__(0, 'other'), 'account_change'),
    (lambda b, a, s, r: r.update(cutover_ms=START), 'window_order'),
    (lambda b, a, s, r: b['intervals'].update(p99_seconds=120), 'sampling_gap'),
    (lambda b, a, s, r: a['intervals'].update(maximum_seconds=300.001), 'sampling_gap'),
    (lambda b, a, s, r: b.update(valid_sample_count=True), 'sampling_counts'),
    (lambda b, a, s, r: a.update(gaps_over_300_seconds=[{}]), 'sampling_counts'),
    (lambda b, a, s, r: r.update(shadow_comparisons=0), 'shadow_discrepancy'),
    (lambda b, a, s, r: r.update(shadow_writes=False), 'shadow_discrepancy'),
    (lambda b, a, s, r: r.update(shadow_mismatches=1), 'shadow_discrepancy'),
    (lambda b, a, s, r: r['events'].pop(), 'scenario_missing'),
    (lambda b, a, s, r: r['events'].pop(0), 'scenario_missing'),
    (lambda b, a, s, r: r['events'][0].update(status='submitted'), 'scenario_invalid'),
    (lambda b, a, s, r: r['events'].append(r['events'][0]), 'scenario_invalid'),
    (lambda b, a, s, r: s.clear(), 'resource_span'),
    (lambda b, a, s, r: s.pop(), 'resource_span'),
    (lambda b, a, s, r: s.pop(10), 'resource_gap'),
    (lambda b, a, s, r: s[42]['first'].update(boot_id='reboot'), 'resource_change'),
    (lambda b, a, s, r: s[42]['last'].update(boot_id='reboot'), 'resource_change'),
    (lambda b, a, s, r: s[12]['first'].update(complete=False), 'resource_partial'),
    (lambda b, a, s, r: s[6]['last']['containers']['value'][CID].update(restart_count=2), 'resource_change'),
    (lambda b, a, s, r: s[11]['last']['containers']['value'][CID]['cgroup']['value'].update(oom_kill=1),
     'resource_oom'),
    (lambda b, a, s, r: s[-1]['last']['mounts']['/']['value'].update(available_inodes=1), 'resource_capacity'),
])
def test_rejects_partial_or_inconsistent_inputs(bundle, change, reason):
    change(*bundle[:4])
    check(bundle[-1](), reason)


def test_binding_and_redacted_cli(bundle):
    paths = bundle[-1]()
    paths[0].write_bytes(paths[0].read_bytes() + b' ')
    check(paths, 'report_binding')
    paths[0].write_text('{"private":0,"private":1}')
    check(paths, 'invalid_or_missing')
    paths[0].unlink()
    check(paths, 'invalid_or_missing')
    args = [sys.executable, '-B', obs.__file__, '--shadow', paths[0], '--cutover', paths[1],
            '--resources', paths[2], '--record', paths[3]]
    for cmd, code in ((args, 1), (args[:-1], 2)):
        p = subprocess.run(cmd, capture_output=True, text=True)
        assert p.returncode == code and 'private' not in p.stdout + p.stderr
        assert 'Traceback' not in p.stderr


def test_resource_uses_sample_schema(monkeypatch, bundle):
    # 通过实际 sample 格式生成器核对序列，所有 Linux 计数器均来自内存。
    counter = iter([8, 10])
    monkeypatch.setattr(resource, 'snapshot', lambda **kw: snapshot(next(counter)))
    times = iter([bundle[2][0]['started_at'], bundle[2][0]['ended_at']])
    monkeypatch.setattr(resource, 'utc', lambda: next(times))
    bundle[2][0] = resource.sample(sleep=lambda _: None)
    check(bundle[-1]())


def test_capacity_pressure_can_be_hidden_by_endpoints(bundle):
    samples = bundle[2]
    samples[50]['last']['mounts']['/']['value']['available_bytes'] -= 10**9
    check(bundle[-1](), 'resource_capacity')


def test_resource_digest_binding(bundle):
    paths = bundle[-1]()
    paths[2].write_bytes(b' ' + paths[2].read_bytes())
    check(paths, 'resource_binding')


def test_sampling_report_interoperability(bundle, tmp_path):
    """用现有工具从合成的逐分钟 Classic 记录生成两份原始报告。"""
    from scripts.risk_evidence_observation_report import build_report
    from ai_tuner.tests.test_risk_evidence_observation_report import point, save

    for index, hours, end in ((0, 24, START - 48 * HOUR), (1, 48, START)):
        root = tmp_path / str(hours)
        start = end - hours * HOUR
        for stamp in range(start, end + 1, 60_000):
            save(root, 'classic-observations', str(stamp), point(stamp))
        generated = build_report(root, start_ms=start, end_ms=end, minimum_hours=hours, now_ms=end)
        bundle[index].clear()
        bundle[index].update(generated)
    check(bundle[-1]())

@pytest.mark.parametrize('key', ['p99_seconds', 'observed_p99_seconds'])
def test_percentile_must_allow_total_elapsed_time(key):
    sample = report(24, END)
    sample['intervals'][key] = 59
    with pytest.raises(obs.Incomplete, match="sampling_gap"):
        obs.sampling(sample, 24)


def test_sparse_samples_cannot_claim_small_percentiles():
    sample = report(24, END)
    sample.update(valid_sample_count=289, distinct_observation_times=289, v1_sample_count=289)
    sample['intervals'].update(count=290, maximum_seconds=300)
    with pytest.raises(obs.Incomplete, match="sampling_gap"):
        obs.sampling(sample, 24)


@pytest.mark.parametrize('left,right,why', [(150000,150000,None), (150000,150001,'sampling_transition'),
                                            (300000,300000,'sampling_transition')])
def test_real_interval_across_cutover(bundle,left,right,why):
    before,after,_,_,write = bundle
    for doc,delta in ((before, -left), (after, right)):
        if delta < 0:
            doc['start_ms'] += delta
        else:
            doc['end_ms'] += delta
            doc['generated_at_ms'] += delta
        doc['requested_duration_hours'] = (doc['end_ms'] - doc['start_ms']) / HOUR
        doc['first_observed_ms'] = doc['start_ms'] + max(delta, 0)
        doc['last_observed_ms'] = doc['end_ms'] + min(delta, 0)
        doc['intervals']['maximum_seconds'] = abs(delta) / 1000
    for doc in (before, after):
        for field in ('start_ms','end_ms','generated_at_ms','first_observed_ms','last_observed_ms'):
            doc[field] -= right
    bundle[3]['cutover_ms'] -= right
    check(write(), why)
