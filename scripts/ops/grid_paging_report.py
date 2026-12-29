"""Stream journalctl -u grid-paging-watch-1218 -o cat into per-minute summaries."""
import datetime
import json
import sys

TZ = datetime.timezone(datetime.timedelta(hours=8))
COUNTERS = ('pgmajfault', 'workingset_refault_anon', 'workingset_refault_file',
            'pgscan_kswapd', 'pgscan_direct', 'si', 'so', 'grid_oom')


def report(lines):
    previous = minute = None
    for line in lines:
        if not line.startswith('{"pgmajfault":'):
            continue
        row = json.loads(line)
        stamp = row['at_ms']
        key = datetime.datetime.fromtimestamp(stamp / 1000, TZ).strftime('%m-%d %H:%M')
        if key != minute:
            if minute is not None:
                yield result
            minute = key
            result = dict(minute=key, samples=0, max_interval_ms=0, guard_ok=True,
                          min_available_kib=row['available_kib'],
                          **dict.fromkeys(COUNTERS, 0))
        result['samples'] += 1
        result['guard_ok'] &= row['guard'] == '0'
        result['min_available_kib'] = min(result['min_available_kib'], row['available_kib'])
        result['peak_swap_kib'] = max(result.get('peak_swap_kib',0), row['swap_kib'])
        result['last_swap_kib'] = row['swap_kib']
        result['last_grid_swap_bytes'] = row['grid_swap']
        for name in ('grid', 'facts', 'tuner', 'postgres'):
            field = name + '_peak_bytes'
            if row[name] is not None:
                result[field] = max(result.get(field, 0), row[name])
        if previous is not None:
            gap = stamp - previous['at_ms']
            if gap < 0 or any(row[k] < previous[k] for k in COUNTERS):
                raise ValueError('nonmonotonic clock or reset counters')
            result['max_interval_ms'] = max(result['max_interval_ms'], gap)
            for k in COUNTERS:
                result[k] += row[k] - previous[k]
        previous = row
    if previous is None:
        raise ValueError('no paging samples')
    yield result


if __name__ == '__main__':
    for summary in report(sys.stdin):
        print(json.dumps(summary))
