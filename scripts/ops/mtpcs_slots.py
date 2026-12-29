"""离线核对固定每小时一次的 MTPCS 调度。传入同一 cron 配置期间的日志及轮转文件。"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re

STRATEGIES = ('btc_eth', 'btc_eth_aggressive')
STATES = ('submitted', 'completed', 'missed', 'error', 'max_instances')


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate field')
    return result


def utc(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('timezone required')
    return stamp.astimezone(timezone.utc)


def audit(paths, strategy, minute, start, end):
    if (strategy not in STRATEGIES or not 0 <= minute < 60 or not paths
            or any(t.utcoffset() != timedelta(0) or t.minute or t.second or t.microsecond
                   for t in (start, end)) or not timedelta(0) < end-start <= timedelta(days=366)):
        raise ValueError('expected UTC hour bounds within one year')
    slots = {start + timedelta(hours=h, minutes=minute): Counter()
             for h in range((end-start)//timedelta(hours=1))}
    outcomes = {}
    for path in paths:
        with Path(path).open('rb') as stream:
            while line := stream.readline(4097):
                if len(line) > 4096:
                    raise ValueError('oversize event')
                row = json.loads(line, object_pairs_hook=unique_fields)
                stamp = utc(row['scheduled_utc'])
                if row['job_id'] != strategy + '_strategy':
                    raise ValueError('unexpected job')
                if not start <= stamp < end:
                    continue
                if (stamp not in slots or row['status'] not in STATES
                        or not re.fullmatch('[0-9a-f]{32}', row['generation'])):
                    raise ValueError('invalid slot, status or generation')
                if 'analysis' in row:
                    if row['status'] != 'completed' or row['analysis'] not in (
                            'signal', 'no_signal', 'symbol_error', 'downstream_error',
                            'data_gap', 'no_symbols', 'run_error'):
                        raise ValueError('invalid analysis')
                    outcomes[stamp] = row['analysis']
                slots[stamp][row['generation'], row['status']] += 1
    result = []
    for stamp, counts in slots.items():
        generations = len({g for g, _ in counts})
        states = {state for _, state in counts}
        if not counts:
            status = 'unknown'
        elif generations > 1 or max(counts.values()) > 1 or len(states - {'submitted'}) > 1:
            status = 'ambiguous'
        elif states == {'max_instances'}:
            status = 'max_instances'
        elif 'max_instances' in states:
            status = 'ambiguous'
        elif 'submitted' not in states or len(states) == 1:
            status = 'incomplete'
        else:
            status = 'returned' if 'completed' in states else next(iter(states - {'submitted'}))
        result.append(dict(scheduled_utc=stamp.isoformat(), status=status, generations=generations,
                           analysis=outcomes.get(stamp, 'unknown') if status == 'returned' else 'unknown',
                           events={s: sum(n for (_, k), n in counts.items() if k == s) for s in sorted(states)}))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strategy', choices=STRATEGIES, required=True)
    parser.add_argument('--minute', type=int, required=True)
    parser.add_argument('--start', type=utc, required=True)
    parser.add_argument('--end', type=utc, required=True)
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    try:
        report = audit(**vars(args))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        parser.error('日志不可读、格式异常或时槽与配置不符')
    print(json.dumps(report))
    raise SystemExit(int(any(row['status'] != 'returned' or row['analysis'] not in ('signal', 'no_signal')
                             for row in report)))
