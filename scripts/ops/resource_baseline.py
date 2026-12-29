"""Linux 只读资源采样。可通过 python3 - sample [--docker] 运行。"""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time


class ProbeError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def require(condition, reason='invalid_data'):
    if not condition:
        raise ProbeError(reason)


def run_bounded(argv, timeout, max_output_bytes, *, on_partial=None):
    """两个输出管道合并计量，超时覆盖读完后等待退出的阶段。"""
    env = {'PATH': os.defpath + ':/usr/local/bin', 'DOCKER_HOST': 'unix:///var/run/docker.sock'}
    deadline = time.monotonic() + timeout
    output = bytearray()
    remaining = max_output_bytes
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as child, selectors.DefaultSelector() as poll:
        try:
            for pipe in (child.stdout, child.stderr):
                poll.register(pipe, selectors.EVENT_READ)
            while poll.get_map():
                left = deadline - time.monotonic()
                require(left > 0, 'timeout')
                for key, _ in poll.select(left):
                    chunk = os.read(key.fd, min(65536, remaining + 1))
                    if not chunk:
                        poll.unregister(key.fd)
                    remaining -= len(chunk)
                    require(remaining >= 0, 'output_limit')
                    if key.fileobj is child.stdout:
                        output.extend(chunk)
            code = child.wait(timeout=max(0, deadline - time.monotonic()))
            # 部分容器消失时，Docker 仍会输出其他容器的投影。
            if code:
                require(on_partial is not None and output, 'command_failed')
                on_partial('command_failed')
        except subprocess.TimeoutExpired:
            raise ProbeError('timeout') from None
        finally:
            if child.poll() is None:
                child.kill()
    return bytes(output)


def collect(failures, field, probe):
    try:
        return {'status': 'ok', 'value': probe()}
    except ProbeError as exc:
        reason = exc.reason
    except FileNotFoundError:
        reason = 'missing'
    except PermissionError:
        reason = 'permission_denied'
    except OSError:
        reason = 'io_error'
    except KeyError:
        reason = 'missing'
    except (ValueError, IndexError, TypeError, OverflowError, AttributeError, RecursionError):
        reason = 'invalid_data'
    failures.append({'field': field, 'reason': reason})
    return {'status': reason, 'value': None}


def read(path):
    return path.read_text(encoding='utf-8').strip()


def counters(path):
    return {k: int(v) for k, v in (line.split() for line in read(path).splitlines())}


def memory(proc):
    fields = {}
    for line in read(proc / 'meminfo').splitlines():
        parts = line.split()
        if parts[-1] == 'kB':
            fields[parts[0].rstrip(':')] = int(parts[1]) * 1024
    return dict(total_bytes=fields['MemTotal'], free_bytes=fields['MemFree'],
                available_bytes=fields['MemAvailable'], cached_bytes=fields['Cached'],
                swap_total_bytes=fields['SwapTotal'],
                swap_used_bytes=fields['SwapTotal'] - fields['SwapFree'])


def cpu_stat(proc):
    lines = read(proc / 'stat').splitlines()
    count = sum(bool(re.match(r'cpu\d+\s', line)) for line in lines)
    parts = lines[0].split()
    require(parts[0] == 'cpu' and len(parts) >= 9 and count)
    # user 和 nice 已包含 guest 和 guest_nice。
    return dict(cpu_count=count, ticks=list(map(int, parts[1:9])))


def swap(proc):
    stats = counters(proc / 'vmstat')
    return {'in': stats['pswpin'], 'out': stats['pswpout']}


def disk(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        stat = os.fstatvfs(fd)
        identity = [os.fstat(fd).st_dev, getattr(stat, 'f_fsid', None)]
        info = Path('/proc/self/fdinfo') / str(fd)
        if sys.platform == 'linux':
            identity.append(int(re.search(r'mnt_id:\s*(\d+)', read(info))[1]))
        return dict(identity=identity, total_bytes=stat.f_blocks * stat.f_frsize,
                    available_bytes=stat.f_bavail * stat.f_frsize,
                    free_bytes=stat.f_bfree * stat.f_frsize,
                    available_inodes=stat.f_favail, total_inodes=stat.f_files)
    finally:
        os.close(fd)


def group_paths(proc, cg, process):
    membership = {}
    for line in read(process / 'cgroup').splitlines():
        _, controllers, path = line.split(':', 2)
        require(path.startswith('/') and '..' not in Path(path).parts)
        for controller in controllers.split(','):
            membership[controller] = path
    paths = {}
    for line in read(proc / 'self/mountinfo').splitlines():
        left, right = line.split(' - ', 1)
        fs, _, options = right.split()[:3]
        if fs not in ('cgroup', 'cgroup2'):
            continue
        root, mount = map(Path, left.split()[3:5])
        try:
            subdir = mount.relative_to('/sys/fs/cgroup')
        except ValueError:
            continue
        require('..' not in subdir.parts)
        for key in ([''] if fs == 'cgroup2' else options.split(',')):
            if key in ('', 'cpu', 'cpuacct', 'memory') and key in membership:
                relative = Path(membership[key]).relative_to(root)
                if relative.parts:
                    paths[key] = cg / subdir / relative
    return paths


def cgroup(proc, cg, process, failures, field, clock):
    paths = group_paths(proc, cg, process)
    v1 = 'memory' in paths or 'cpuacct' in paths
    require(v1 or '' in paths, 'unsupported')
    result = {'version': 1 if v1 else 2}

    def metric(key, probe):
        item = collect(failures, field + '.' + key, probe)
        result[key] = item['value']
        if item['status'] != 'ok':
            result.setdefault('unavailable', {})[key] = item['status']

    def limit():
        if v1:
            quota = read(paths['cpu'] / 'cpu.cfs_quota_us')
            period = read(paths['cpu'] / 'cpu.cfs_period_us')
        else:
            quota, period = read(paths[''] / 'cpu.max').split()
        if quota in ('max', '-1'):
            return None
        require(int(period) > 0 and int(quota) > 0)
        return int(quota) / int(period)

    if clock:
        result['observed_monotonic'] = clock()
    if v1:
        metric('cpu_usage_ns', lambda: int(read(paths['cpuacct'] / 'cpuacct.usage')))
        metric('memory_current_bytes', lambda: int(read(paths['memory'] / 'memory.usage_in_bytes')))
        metric('memory_limit_bytes', lambda: int(read(paths['memory'] / 'memory.limit_in_bytes')))
        metric('memory_failcnt', lambda: int(read(paths['memory'] / 'memory.failcnt')))
        metric('oom_kill', lambda: counters(paths['memory'] / 'memory.oom_control')['oom_kill'])
    else:
        base = paths['']
        metric('cpu_usage_ns', lambda: counters(base / 'cpu.stat')['usage_usec'] * 1000)
        metric('memory_current_bytes', lambda: int(read(base / 'memory.current')))
        metric('memory_limit_bytes', lambda: parse_limit(read(base / 'memory.max')))
        metric('oom_kill', lambda: counters(base / 'memory.events')['oom_kill'])
        metric('oom', lambda: counters(base / 'memory.events')['oom'])
        # 可选内核计数器独立标记状态，不影响必需项的完整性。
        extras = {
            'memory_peak_bytes': lambda: int(read(base / 'memory.peak')),
            'memory_events_max': lambda: counters(base / 'memory.events')['max'],
            'swap_current_bytes': lambda: int(read(base / 'memory.swap.current')),
            'anon_bytes': lambda: counters(base / 'memory.stat')['anon'],
            'file_bytes': lambda: counters(base / 'memory.stat')['file'],
            'throttled_usec': lambda: counters(base / 'cpu.stat')['throttled_usec'],
        }
        result['optional'] = {key: collect([], key, probe) for key, probe in extras.items()}
    metric('cpu_limit_cores', limit)
    return result


def parse_limit(value):
    return None if value == 'max' else int(value)


FIELDS = dict(id='Id', name='Name', pid='State.Pid', started_at='State.StartedAt',
              restart_count='RestartCount', oom_killed='State.OOMKilled',
              memory_limit_bytes='HostConfig.Memory', nano_cpus='HostConfig.NanoCpus',
              cpu_quota='HostConfig.CpuQuota', cpu_period='HostConfig.CpuPeriod')
FORMAT = '{' + ','.join('"' + k + '":{{json .' + v + '}}' for k, v in FIELDS.items()) + '}'


def start_ticks(process):
    return int(read(process / 'stat').rsplit(')', 1)[1].split()[19])


def containers(proc, cg, run, failures, clock):
    ids = run(['docker', 'ps', '--quiet', '--no-trunc']).decode().split()
    require(len(ids) <= 256 and all(re.fullmatch('[a-f0-9]{64}', cid) for cid in ids))

    def inspect(raw, cid):
        item = {k: raw[k] for k in FIELDS if k != 'name'}
        require(item['id'] == cid and type(item['pid']) is int and item['pid'] > 0)
        require(type(item['oom_killed']) is bool and isinstance(item['started_at'], str))
        for key in ('restart_count', 'memory_limit_bytes', 'nano_cpus', 'cpu_quota', 'cpu_period'):
            require(type(item[key]) is int)
        if 'name' in raw:
            item['name'] = raw['name'].lstrip('/')
        return item

    result = {}
    for offset in range(0, len(ids), 16):
        batch = ids[offset:offset + 16]
        response = collect(failures, 'docker.inspect',
                           lambda: run(['docker', 'inspect', '--format', FORMAT, *batch]))
        for line in (response['value'] or b'').splitlines():
            raw = collect(failures, 'docker.projection', lambda: json.loads(line))['value']
            if not isinstance(raw, dict) or raw.get('id') not in batch:
                failures.append(dict(field='docker.inspect', reason='invalid_data'))
                continue
            cid = raw['id']
            meta = collect(failures, cid, lambda: inspect(raw, cid))
            result[cid] = meta['value'] or {'status': meta['status']}
        for cid in batch:
            if cid not in result:
                reason = 'missing' if response['status'] == 'ok' else response['status']
                failures.append(dict(field=cid, reason=reason))
                result[cid] = {'status': reason}
    # 先完成所有容器检查，再对各组分别计时。
    for cid, item in result.items():
        if 'pid' not in item:
            continue
        process = proc / str(item['pid'])
        item['process_start_ticks'] = collect(failures, cid + '.start', lambda: start_ticks(process))['value']

        def verified_group():
            value = cgroup(proc, cg, process, failures, cid, clock)
            require(start_ticks(process) == item['process_start_ticks'], 'identity_changed')
            return value

        item['cgroup'] = collect(failures, cid + '.cgroup', verified_group)
    return result


def snapshot(proc_root='/proc', cgroup_root='/sys/fs/cgroup', mounts=('/',), docker=False,
             runner=run_bounded, timeout=3, max_output_bytes=65536, clock=None):
    proc, cg = Path(proc_root), Path(cgroup_root)
    failures = []

    def run(argv):
        options = dict(timeout=timeout, max_output_bytes=max_output_bytes)
        if runner is run_bounded and argv[1] == 'inspect':
            options['on_partial'] = lambda reason: failures.append(dict(field='docker.inspect', reason=reason))
        return runner(argv, **options)

    inventory = {'status': 'disabled', 'value': None}
    if docker:
        inventory = collect(failures, 'docker', lambda: containers(proc, cg, run, failures, clock))
    observed = clock() if clock else None
    host = dict(cpu=collect(failures, 'cpu', lambda: cpu_stat(proc)),
                memory=collect(failures, 'memory', lambda: memory(proc)),
                swap_pages=collect(failures, 'swap_pages', lambda: swap(proc)))
    host['pressure'] = {kind: collect(failures, 'pressure.' + kind,
                                      lambda: read(proc / 'pressure' / kind))
                        for kind in ('cpu', 'memory', 'io')}
    boot = collect(failures, 'boot_id', lambda: read(proc / 'sys/kernel/random/boot_id') or None)
    disks = {str(p): collect(failures, str(p), lambda: disk(p)) for p in mounts}
    return dict(boot_id=boot['value'], cpu_count=(host['cpu']['value'] or {}).get('cpu_count'),
                host=host, mounts=disks, containers=inventory, failures=failures,
                complete=not failures, observed_monotonic=observed)


def available(item):
    require(item and item.get('status') == 'ok' and item.get('value') is not None, 'missing')
    return item['value']


def delta(a, b, counter=False):
    require(a is not None and b is not None, 'missing')
    require(type(a) is int and type(b) is int)
    require(not counter or b >= a >= 0, 'counter_reset')
    return b - a


def changes(a, b, keys):
    return {key + '_delta': delta(a[key], b[key]) for key in keys}


def same(a, b, keys):
    for key in keys:
        require(a.get(key) is not None and b.get(key) is not None, 'missing')
        require(a[key] == b[key], 'identity_changed')


def container_change(first, last, seconds, count):
    same(first, last, ('id', 'pid', 'process_start_ticks', 'started_at', 'restart_count'))
    a, b = available(first['cgroup']), available(last['cgroup'])
    same(a, b, ('version',))
    if 'observed_monotonic' in a or 'observed_monotonic' in b:
        seconds = b['observed_monotonic'] - a['observed_monotonic']
    require(math.isfinite(seconds) and seconds > 0, 'invalid_interval')
    result = dict(elapsed_seconds=seconds)
    counters_available = ('cpu_usage_ns', 'oom_kill', 'oom' if a['version'] == 2 else 'memory_failcnt')
    for key in counters_available + ('memory_current_bytes',):
        change = collect([], key, lambda: delta(a.get(key), b.get(key), key in counters_available))
        if change['status'] != 'ok':
            result.setdefault('unavailable', {})[key] = change['status']
            continue
        result[key + '_delta'] = change['value']
        if key == 'cpu_usage_ns':
            percent = change['value'] / 1e7 / seconds
            require(math.isfinite(percent))
            result.update(single_core_percent=percent, host_capacity_percent=percent / count)
    return result


def difference(a, b, seconds, failures, include_rates):
    def check_boot():
        require(a.get('boot_id') and b.get('boot_id'), 'missing')
        require(a['boot_id'] == b['boot_id'], 'boot_changed')
        require(seconds > 0 and math.isfinite(seconds), 'invalid_interval')

    def measure(field, fn):
        def checked():
            check_boot()
            return fn()
        return collect(failures, field, checked)

    def cpu_count():
        same(a, b, ('cpu_count',))
        require(a['cpu_count'] > 0)
        return a['cpu_count']

    def pair(name):
        return available(a['host'][name]), available(b['host'][name])

    def cpu():
        cpu_count()
        x, y = pair('cpu')
        require(len(x['ticks']) == len(y['ticks']) == 8)
        ticks = [delta(i, j, True) for i, j in zip(x['ticks'], y['ticks'])]
        total = sum(ticks)
        require(total > 0, 'no_ticks')
        return dict(busy_percent=(total - ticks[3] - ticks[4]) * 100 / total,
                    iowait_percent=ticks[4] * 100 / total)

    def pages():
        x, y = pair('swap_pages')
        return {k: delta(x[k], y[k], True) for k in ('in', 'out')}

    def mount(path):
        x, y = available(a['mounts'][path]), available(b['mounts'][path])
        same(x, y, ('identity',))
        return changes(x, y, ('available_bytes', 'free_bytes', 'available_inodes'))

    result = {}
    if include_rates:
        result.update(host_cpu=measure('host_cpu', cpu), swap_pages=measure('swap_pages', pages))
    result['memory'] = measure('memory', lambda: changes(*pair('memory'), ('available_bytes', 'swap_used_bytes')))
    result['mounts'] = {p: measure(p, lambda: mount(p)) for p in sorted(set(a['mounts']) | set(b['mounts']))}
    x, y = (s['containers']['value'] or {} for s in (a, b))
    if a['containers']['status'] != b['containers']['status']:
        failures.append(dict(field='containers', reason='missing'))
    result['containers'] = {
        cid: measure(cid, lambda: container_change(x[cid], y[cid], seconds, cpu_count()))
        for cid in sorted(set(x) | set(y))
    }
    for cid, record in result['containers'].items():
        unavailable = (record['value'] or {}).get('unavailable', {})
        for key, reason in unavailable.items():
            failures.append(dict(field=cid + '.' + key, reason=reason))
        if unavailable:
            record['status'] = next(iter(unavailable.values()))
    return result


def utc():
    return datetime.now(timezone.utc).isoformat()


def sample(interval=2, sleep=time.sleep, monotonic=time.monotonic, **kwargs):
    started = utc()
    first = snapshot(clock=monotonic, **kwargs)
    sleep(interval)
    last = snapshot(clock=monotonic, **kwargs)
    ended = utc()
    start, end = first['observed_monotonic'], last['observed_monotonic']
    failures = first['failures'] + last['failures']
    metrics = difference(first, last, end - start, failures, True)
    return dict(schema_version=1, kind='sample', started_at=started, ended_at=ended,
                start_monotonic=start, end_monotonic=end, elapsed_seconds=end-start,
                first=first, last=last, interval=metrics, complete=not failures, failures=failures)


def validate_snapshot(snap, end):
    require(isinstance(snap['complete'], bool))
    require(snap['boot_id'] is None or isinstance(snap['boot_id'], str))
    count = snap['cpu_count']
    require(count is None or (type(count) is int and count > 0))
    if snap.get('observed_monotonic') is not None:
        require(snap['observed_monotonic'] == end)
    require(all(isinstance(snap[k], dict) for k in ('host', 'mounts', 'containers')))
    memory_item = snap['host']['memory']
    if memory_item['status'] == 'ok':
        for key in ('available_bytes', 'swap_used_bytes'):
            require(type(memory_item['value'][key]) is int)
    for entry in snap['mounts'].values():
        if entry['status'] == 'ok':
            require(isinstance(entry['value']['identity'], list) and entry['value']['identity'])
            for key in ('available_bytes', 'free_bytes', 'available_inodes'):
                require(type(entry['value'][key]) is int)
    inventory = snap['containers']
    require(isinstance(inventory['value'], dict) if inventory['status'] == 'ok' else inventory['value'] is None)
    for cid, item in (inventory['value'] or {}).items():
        require(re.fullmatch('[a-f0-9]{64}', cid) and isinstance(item, dict))
        if 'id' not in item:
            require('status' in item)
            continue
        require(item['id'] == cid and isinstance(item['started_at'], str))
        for key in ('pid', 'restart_count', 'process_start_ticks'):
            require(type(item[key]) is int or (key == 'process_start_ticks' and item[key] is None))
        group = item['cgroup']['value']
        if group is None:
            continue
        require(type(group['version']) is int and group['version'] in (1, 2))
        for key in ('cpu_usage_ns', 'memory_current_bytes', 'oom_kill', 'oom', 'memory_failcnt'):
            require(group.get(key) is None or type(group[key]) is int)
        if 'observed_monotonic' in group:
            timestamp = group['observed_monotonic']
            require(type(timestamp) in (float, int) and 0 <= timestamp <= end)


def compare(before, after):
    failures = []
    for label, report in [('before', before), ('after', after)]:
        require(report['schema_version'] == 1 and report['kind'] == 'sample')
        require(type(report['complete']) is bool and isinstance(report['failures'], list))
        for key in ('start_monotonic', 'end_monotonic', 'elapsed_seconds'):
            require(type(report[key]) in (float, int) and math.isfinite(report[key]))
        require(report['end_monotonic'] > report['start_monotonic'] and report['elapsed_seconds'] > 0)
        for key in ('started_at', 'ended_at'):
            require(datetime.fromisoformat(report[key].replace('Z', '+00:00')).tzinfo is not None)
        require(math.isclose(report['elapsed_seconds'], report['end_monotonic'] - report['start_monotonic']))
        validate_snapshot(report['first'], report['start_monotonic'])
        validate_snapshot(report['last'], report['end_monotonic'])
        if not report['complete'] or report['failures'] or not report['last']['complete']:
            failures.append(dict(field=label, reason='partial_sample'))
    seconds = after['end_monotonic'] - before['end_monotonic']
    a, b = before['last'], after['last']
    metrics = difference(a, b, seconds, failures, False)
    valid_span = a.get('boot_id') and a['boot_id'] == b.get('boot_id') and seconds > 0
    return dict(schema_version=1, kind='compare', started_at=before['ended_at'], ended_at=after['ended_at'],
                elapsed_seconds=seconds if valid_span else None, host={'memory': metrics['memory']},
                mounts=metrics['mounts'], containers=metrics['containers'],
                failures=failures, complete=not failures)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ProbeError('invalid_arguments')


def load(path):
    with open(path, 'rb') as stream:
        data = stream.read(16 * 1024 * 1024 + 1)
    require(len(data) <= 16 * 1024 * 1024)
    return json.loads(data)


def main():
    parser = Parser(allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    sampler = commands.add_parser('sample', allow_abbrev=False)
    sampler.add_argument('--interval', type=float, default=2)
    sampler.add_argument('--mount', action='append', dest='mounts')
    sampler.add_argument('--timeout', type=float, default=3)
    sampler.add_argument('--max-output-bytes', type=int, default=65536)
    sampler.add_argument('--docker', action='store_true')
    sampler.add_argument('--proc-root', default='/proc')
    sampler.add_argument('--cgroup-root', default='/sys/fs/cgroup')
    diff = commands.add_parser('compare')
    diff.add_argument('before')
    diff.add_argument('after')
    options = vars(parser.parse_args())
    if options.pop('command') == 'compare':
        result = compare(load(options['before']), load(options['after']))
    else:
        require(0 < options['interval'] <= 86400 and 0 < options['timeout'] <= 300)
        require(0 < options['max_output_bytes'] <= 1048576)
        options['mounts'] = options['mounts'] or ['/']
        require(len(options['mounts']) <= 64 and all(os.path.isabs(p) for p in options['mounts']))
        result = sample(**options)
    print(json.dumps(result, allow_nan=False))


if __name__ == '__main__':
    try:
        main()
    except (ProbeError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        sys.exit('参数或输入无效')
