"""只读核对两份 Classic 原始采样报告、切换记录和后续七日资源序列。"""
import argparse
from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ops import resource_baseline as resource
from scripts.ops.handoff_inventory import _reject_constant, _timestamp, _unique

HOUR_MS = 3_600_000
FRESH_MS = 120_000
MAX_BYTES = 8 * 1024 * 1024
BEIJING = timezone(timedelta(hours=8))


class Incomplete(Exception):
    """只向标准输出返回预定义的缺项类别。"""


def require(ok, reason):
    if not ok:
        raise Incomplete(reason)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def integer(value):
    return type(value) is int and value >= 0


def digest(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def finite_float(text):
    value = float(text)
    require(math.isfinite(value), 'invalid_or_missing')
    return value


def parse(data):
    require(len(data) <= MAX_BYTES, 'oversize')
    return json.loads(data.decode('utf-8'), object_pairs_hook=_unique,
                      parse_constant=_reject_constant, parse_float=finite_float)


def read(path):
    with path.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    return parse(data), hashlib.sha256(data).hexdigest()


def sampling(row, hours):
    """只接受原始采样工具的单账户报告，独立复核跨度、间隔统计和失败证据。"""
    require(type(row['schema_version']) is int and row['schema_version'] == 1
            and row['scope'] == 'raw_classic_observation_sampling_only'
            and row['status'] == 'pass' and row['financial_evidence_verified'] is False
            and integer(row['minimum_hours']) and row['minimum_hours'] == hours, 'sampling_status')
    start, end, generated = (row[k] for k in ('start_ms', 'end_ms', 'generated_at_ms'))
    span = row['observed_span_hours']
    duration = (end - start) / HOUR_MS
    require(all(integer(t) for t in (start, end, generated))
            and end <= generated and number(span) and hours <= span <= duration
            and row['requested_duration_hours'] == duration, 'sampling_time')
    identities = row['account_identities']
    require(isinstance(identities, list) and len(identities) == 1 and isinstance(identities[0], list)
            and len(identities[0]) == 2 and isinstance(identities[0][0], str)
            and identities[0][0].strip() and digest(identities[0][1]), 'sampling_identity')
    counts = [row[k] for k in ('valid_sample_count', 'distinct_observation_times',
                               'v1_sample_count', 'v2_sample_count', 'invalid_sample_count')]
    total, distinct, v1, v2, invalid = counts
    require(all(map(integer, counts)) and total == v1 + v2 and total >= distinct >= 2
            and invalid == 0 and all(row[k] == [] for k in ('invalid_samples', 'failure_reasons',
                                    'insufficient_reasons', 'gaps_over_300_seconds')), 'sampling_counts')
    metrics = row['intervals']
    peak = metrics['maximum_seconds']
    require(integer(metrics['count']) and metrics['count'] == distinct + 1
            and metrics['percentile_method'] == 'nearest_rank_including_boundaries'
            and number(peak) and 0 < peak <= 300 and peak * (distinct + 1) >= duration * 3600 - 1e-6
            and peak * (distinct - 1) >= span * 3600 - 1e-6
            and all(number(metrics[k]) and 0 < metrics[k] < 120 and metrics[k] <= peak
                    for k in ('p99_seconds', 'observed_p99_seconds')), 'sampling_gap')
    # nearest rank 要求至少前 k 个间隔不超过 P99，余下的也不能超过最大值。
    for count, elapsed, key in ((distinct - 1, span, 'observed_p99_seconds'),
                                (distinct + 1, duration, 'p99_seconds')):
        rank = (99 * count + 99) // 100
        require(rank * metrics[key] + (count - rank) * peak >= elapsed * 3600 - 1e-6,
                'sampling_gap')
    first, last = row.get('first_observed_ms'), row.get('last_observed_ms')
    require(integer(first) and integer(last) and start <= first < last <= end
            and (last - first) / HOUR_MS == span
            and max(first - start, end - last) <= peak * 1000 + 1e-6, 'sampling_endpoints')
    return identities[0], start, end, generated


def _capacity(window, elapsed, disk, demand):
    # 对每个末点取向前至少 48 小时的最近观测，保留最耗空间窗口的 30 日需求。
    fields = ('available_bytes', 'available_inodes')
    window.append((elapsed, {key: disk[key] for key in fields}))
    while len(window) > 1 and elapsed - window[1][0] >= 48 * 3600:
        window.popleft()
    start, earlier = window[0]
    if elapsed - start >= 48 * 3600:
        for key in fields:
            need = math.ceil((earlier[key] - disk[key]) * 30 * 86400 / (elapsed - start))
            demand[key] = max(demand[key], need)
            require(disk[key] >= demand[key], 'resource_capacity')


def resources(path, after_ms, expected_hash):
    """逐行重算短测和相邻区间差分，不能仅信任 complete 或首尾两条记录。"""
    first = previous = None
    count = 0
    peak_busy = 0
    minimum_free = None
    window = deque()
    demand = dict(available_bytes=0, available_inodes=0)
    content = hashlib.sha256()
    with path.open('rb') as stream:
        while data := stream.readline(MAX_BYTES + 1):
            count += 1
            require(count <= 20_000, 'resource_limit')
            content.update(data)
            sample = parse(data)
            start, end = (_timestamp(sample[k]) for k in ('started_at', 'ended_at'))
            stamp = int(end.timestamp() * 1000)
            if previous is None:
                first = sample
                origin = end
                require(0 <= stamp - after_ms <= HOUR_MS, 'resource_start')
            else:
                require(previous_end <= start and 0 < (end - previous_end).total_seconds() <= 3600,
                        'resource_gap')
            elapsed = (end - origin).total_seconds()
            # compare 同时校验采样结构、单调钟、主机、挂载和各容器进程身份。
            if previous is not None:
                require(resource.compare(previous, sample)['complete'], 'resource_change')
            require(type(sample['schema_version']) is int and sample['schema_version'] == 1
                    and sample['kind'] == 'sample' and sample['complete'] is True
                    and sample['failures'] == [], 'resource_partial')
            require(start < end and 0 < sample['elapsed_seconds'] <= 3600
                    and abs((end - start).total_seconds() - sample['elapsed_seconds']) <= 120
                    and abs(elapsed - (sample['end_monotonic'] - first['end_monotonic'])) <= 120,
                    'resource_clock')
            for snapshot in (sample['first'], sample['last']):
                require(snapshot['complete'] is True and snapshot['failures'] == []
                        and resource.available(snapshot['containers']), 'resource_partial')
                disk = resource.available(snapshot['mounts']['/'])
                require(disk['available_bytes'] > 0 and disk['available_inodes'] > 0, 'resource_capacity')
                minimum_free = min(minimum_free or disk['available_bytes'], disk['available_bytes'])
                for container in resource.available(snapshot['containers']).values():
                    require(container['oom_killed'] is False, 'resource_oom')
            # 在短测的头尾以及相邻短测之间都检查计数器，防止漏掉区间中的重启或 OOM。
            pairs = [(sample['first'], sample['last'], sample['elapsed_seconds'])]
            if previous is not None:
                pairs.append((previous['last'], sample['first'],
                              sample['start_monotonic'] - previous['end_monotonic']))
            for a, b, seconds in pairs:
                failures = []
                delta = resource.difference(a, b, seconds, failures, True)
                require(not failures, 'resource_change')
                peak_busy = max(peak_busy, resource.available(delta['host_cpu'])['busy_percent'])
                for item in delta['containers'].values():
                    metrics = resource.available(item)
                    require(metrics['oom_kill_delta'] == 0 and metrics.get('oom_delta', 0) == 0,
                            'resource_oom')
            _capacity(window, elapsed, resource.available(sample['last']['mounts']['/']), demand)
            previous, previous_end = sample, end
    require(count >= 2 and elapsed >= 7 * 86400, 'resource_span')
    require(content.hexdigest() == expected_hash, 'resource_binding')
    # 用实测完整窗口的净消耗做线性压力提示，磁盘释放不折算为未来增长额度。
    change = resource.compare(first, previous)
    require(change['complete'], 'resource_change')
    disk_delta = resource.available(change['mounts']['/'])
    last_disk = resource.available(previous['last']['mounts']['/'])
    for field in ('available_bytes', 'available_inodes'):
        used = max(0, -disk_delta[field + '_delta'])
        require(last_disk[field] * elapsed >= used * 30 * 86400, 'resource_capacity')
    return origin, end, dict(samples=count, hours=round(elapsed / 3600, 3),
                             peak_busy_percent=round(peak_busy, 3),
                             minimum_available_bytes=minimum_free,
                             worst_48h_projected_30d_bytes=demand['available_bytes'],
                             worst_48h_projected_30d_inodes=demand['available_inodes'],
                             available_bytes_delta=disk_delta['available_bytes_delta'],
                             available_inodes_delta=disk_delta['available_inodes_delta'])


def scenarios(events, start, end):
    seen = set()
    mornings = set()
    kinds = set()
    require(isinstance(events, list), 'scenario_missing')
    for item in events:
        at = _timestamp(item['observed_at'])
        kind = item['kind']
        ref = item['receipt_sha256']
        require(kind in ('morning', 'maintenance', 'archive', 'release') and start <= at <= end
                and item['status'] == 'completed' and digest(ref) and ref not in seen, 'scenario_invalid')
        seen.add(ref)
        kinds.add(kind)
        if kind == 'morning':
            local = at.astimezone(BEIJING)
            require(local.hour < 12, 'scenario_invalid')
            mornings.add(local.date())
    days = sorted(mornings)
    consecutive = any(right - left == timedelta(days=6) for left, right in zip(days, days[6:]))
    require(consecutive and 'maintenance' in kinds and kinds & {'archive', 'release'},
            'scenario_missing')


def check(shadow, cutover, resources_path, record, *, now_ms=None):
    report = dict(scope='offline_consistency_only', consistent=False, production_verified=False,
                  trading_may_resume=False, writers_may_stop=False, blockers=[])
    try:
        before, before_hash = read(shadow)
        after, after_hash = read(cutover)
        log, _ = read(record)
        identity, _, boundary, first_generated = sampling(before, 24)
        other, start, end, second_generated = sampling(after, 48)
        require(identity == other, 'account_change')
        require(integer(log['schema_version']) and log['schema_version'] == 1
                and log['shadow_sha256'] == before_hash and log['cutover_sha256'] == after_hash,
                'report_binding')
        require(integer(log['cutover_ms']) and boundary == log['cutover_ms'] == start, 'window_order')
        require(0 <= after['first_observed_ms'] - before['last_observed_ms'] <= 300000,
                'sampling_transition')
        require(integer(log['shadow_comparisons']) and log['shadow_comparisons'] > 0
                and all(integer(log[k]) and log[k] == 0 for k in ('shadow_writes', 'shadow_mismatches')),
                'shadow_discrepancy')
        origin, last, summary = resources(resources_path, end, log['resources_sha256'])
        scenarios(log['events'], origin, last)
        # 历史窗口自然比末次采样更早，按对应窗口结束或本次重算时间核对报告时效。
        now = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else now_ms
        require(0 <= now - int(last.timestamp() * 1000) <= FRESH_MS, 'resource_stale')
        for generated, finish in ((first_generated, boundary), (second_generated, end)):
            require(generated <= now and min(now - generated, generated - finish) <= FRESH_MS,
                    'report_stale')
        report.update(consistent=True, resources=summary)
    except Incomplete as exc:
        report['blockers'].append(str(exc))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, ArithmeticError,
            IndexError, RecursionError, resource.ProbeError):
        report['blockers'].append('invalid_or_missing')
    return report


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '请提供两份采样报告、资源序列和切换记录。\n')


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    for key in ('shadow', 'cutover', 'resources', 'record'):
        parser.add_argument('--' + key, type=Path, required=True)
    args = parser.parse_args()
    result = check(args.shadow, args.cutover, args.resources, args.record)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result['consistent'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
