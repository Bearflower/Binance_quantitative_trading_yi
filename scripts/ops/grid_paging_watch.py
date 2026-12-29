"""Read-only cgroup v2 sampling. Pass immutable Docker cgroup paths, grid first."""
import json
import sys
import time
from pathlib import Path

COUNTERS = ('pgmajfault', 'workingset_refault_anon', 'workingset_refault_file',
            'pgscan_kswapd', 'pgscan_direct')
NAMES = ('grid', 'facts', 'tuner', 'postgres')


def fields(path):
    return {k.rstrip(':'): int(v) for k, v, *_ in
            (line.split() for line in path.read_text().splitlines())}


def sample(groups):
    grid = groups['grid']
    stat = fields(grid / 'memory.stat')
    mem = fields(Path('/proc/meminfo'))
    vm = fields(Path('/proc/vmstat'))
    row = {k: stat[k] for k in COUNTERS}
    row.update(at_ms=time.time_ns() // 1000000, available_kib=mem['MemAvailable'],
               swap_kib=mem['SwapTotal'] - mem['SwapFree'], si=vm['pswpin'], so=vm['pswpout'],
               grid_swap=int((grid / 'memory.swap.current').read_text()),
               guard=(grid / 'memory.swap.max').read_text().strip(),
               grid_oom=fields(grid / 'memory.events')['oom_kill'])
    for name, group in groups.items():
        try:
            row[name] = int((group / 'memory.current').read_text())
        except FileNotFoundError:
            if name == 'grid':
                raise
            row[name] = None
    return row


def emit(row):
    print(json.dumps(row, separators=(',', ':')), flush=True)


def main(args):
    duration = int(args[0])
    if len(args) != 5 or not 0 < duration <= 86400:
        raise ValueError('seconds (1..86400) and four cgroup paths required')
    groups = dict(zip(NAMES, map(Path, args[1:])))
    start = time.monotonic()
    prev = sample(groups)
    emit(prev)
    last = start
    while time.monotonic() - start < duration:
        time.sleep(2)
        row = sample(groups)
        now = time.monotonic()
        # Higher resolution around monthly execution collection and reclaim bursts.
        wall = time.localtime()
        if (now - last >= 60 or (wall.tm_min in (49, 50, 51)) or
                row['pgmajfault'] - prev['pgmajfault'] >= 50 or
                row['so'] - prev['so'] >= 256 or row['guard'] != prev['guard'] or
                row['grid_oom'] != prev['grid_oom'] or row['grid_swap'] > prev['grid_swap']):
            emit(row)
            last = now
        prev = row
    emit(prev)


if __name__ == '__main__':
    main(sys.argv[1:])
