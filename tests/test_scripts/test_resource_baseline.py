"""只读资源基线：全部采样通过离线 Linux 文件树验证。"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/ops/resource_baseline.py'


@pytest.fixture
def rb():
    assert SCRIPT.exists(), '需要实现只读资源基线工具'
    spec = importlib.util.spec_from_file_location('resource_baseline', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def put(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


@pytest.fixture
def linux(tmp_path):
    proc, cg = tmp_path / 'proc', tmp_path / 'cgroup'
    put(proc, 'sys/kernel/random/boot_id', 'boot-a\n')
    put(proc, 'stat', 'cpu 100 10 40 800 30 10 10 0 0 0\ncpu0 0\ncpu1 0\n')
    put(proc, 'meminfo', 'MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 600 kB\nCached: 400 kB\nSwapTotal: 200 kB\nSwapFree: 150 kB\n')
    put(proc, 'vmstat', 'pswpin 10\npswpout 20\n')
    for kind in ('cpu', 'memory', 'io'):
        put(proc, 'pressure/' + kind, 'some avg10=0.00 avg60=0.00 avg300=0.00 total=5\n')
    put(proc, 'self/mountinfo', '30 1 0:29 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n')
    put(proc, '42/stat', '42 (name with ) spaces) S ' + ' '.join(['0'] * 18 + ['1234', '0']) + '\n')
    put(proc, '42/cgroup', '0::/docker/a\n')
    for name, text in {'memory.current': '4096', 'memory.max': 'max', 'memory.events': 'oom 2\noom_kill 1\n', 'cpu.stat': 'usage_usec 1000000\n', 'cpu.max': '200000 100000'}.items():
        put(cg, 'docker/a/' + name, text)
    return proc, cg


def snap(rb, linux, **kw):
    return rb.snapshot(proc_root=linux[0], cgroup_root=linux[1], mounts=[], **kw)


def docker_runner(rb, usage=None):
    container_id = 'a' * 64
    def run(argv, **kwargs):
        if argv == ['docker', 'ps', '--quiet', '--no-trunc']:
            return container_id.encode()
        assert argv[:3] == ['docker', 'inspect', '--format']
        assert argv[-1] == container_id
        assert 'Env' not in argv[3] and 'Health' not in argv[3] and 'Cmd' not in argv[3]
        return json.dumps({'id': container_id, 'pid': 42, 'started_at': '2026-12-12T00:00:00Z', 'restart_count': 0, 'oom_killed': False, 'memory_limit_bytes': 0, 'nano_cpus': 0, 'cpu_quota': 0, 'cpu_period': 0}).encode()
    return run


def test_mem_available_is_not_free_plus_cache(rb, linux):
    s = snap(rb, linux)
    assert s['host']['memory']['value']['available_bytes'] == 600 * 1024
    assert s['host']['memory']['value']['free_bytes'] == 100 * 1024
    assert s['host']['memory']['value']['swap_used_bytes'] == 50 * 1024
    assert s['cpu_count'] == 2
    assert s['complete'] is True


def test_sample_cpu_uses_actual_elapsed_and_excludes_guest_double_count(rb, linux):
    ticks = iter([10.0, 12.0])
    def sleep(_):
        put(linux[0], 'stat', 'cpu 150 10 40 850 40 10 10 0 50 0\ncpu0 0\ncpu1 0\n')
        put(linux[0], 'vmstat', 'pswpin 12\npswpout 23\n')
    result = rb.sample(interval=1, proc_root=linux[0], cgroup_root=linux[1], mounts=[], sleep=sleep, monotonic=lambda: next(ticks))
    assert result['elapsed_seconds'] == 2
    assert result['interval']['host_cpu']['value']['busy_percent'] == pytest.approx(50 / 110 * 100)
    assert result['interval']['host_cpu']['value']['iowait_percent'] == pytest.approx(10 / 110 * 100)
    assert result['interval']['swap_pages']['value'] == {'in': 2, 'out': 3}
    assert result['schema_version'] == 1


def test_mount_reports_identity_bytes_and_inodes(rb, linux, tmp_path):
    result = rb.snapshot(proc_root=linux[0], cgroup_root=linux[1], mounts=[str(tmp_path)])
    disk = result['mounts'][str(tmp_path)]['value']
    st = os.statvfs(tmp_path)
    assert disk['available_bytes'] == st.f_bavail * st.f_frsize
    assert disk['available_inodes'] == st.f_favail
    assert disk['identity']


@pytest.mark.parametrize('missing', ['meminfo', 'vmstat', 'pressure/cpu'])
def test_missing_is_unknown_and_partial(rb, linux, missing):
    (linux[0] / missing).unlink()
    s = snap(rb, linux)
    assert s['complete'] is False
    assert any(f['reason'] == 'missing' for f in s['failures'])
    assert s['boot_id'] == 'boot-a'


def test_permission_is_classified_without_raw_exception(rb, linux, monkeypatch):
    original = Path.read_text
    def read(path, *a, **kw):
        if path.name == 'meminfo':
            raise PermissionError('SECRET_RAW_EXCEPTION')
        return original(path, *a, **kw)
    monkeypatch.setattr(Path, 'read_text', read)
    result = snap(rb, linux)
    assert result['host']['memory']['status'] == 'permission_denied'
    assert 'SECRET' not in json.dumps(result)


def test_docker_v2_and_safe_projection(rb, linux):
    s = snap(rb, linux, docker=True, runner=docker_runner(rb))
    c = s['containers']['value']['a' * 64]
    assert c['process_start_ticks'] == 1234
    assert c['cgroup']['value']['memory_current_bytes'] == 4096
    assert c['cgroup']['value']['memory_limit_bytes'] is None
    assert c['cgroup']['value']['cpu_usage_ns'] == 1000000000
    assert c['cgroup']['value']['oom_kill'] == 1
    assert c['cgroup']['value']['cpu_limit_cores'] == 2
    assert s['complete']


def test_cgroup_v1(rb, linux):
    proc, cg = linux
    put(proc, '42/cgroup', '5:memory:/docker/a\n4:cpu,cpuacct:/docker/a\n')
    put(proc, 'self/mountinfo', '30 1 0:29 / /sys/fs/cgroup/memory rw - cgroup cgroup rw,memory\n31 1 0:30 / /sys/fs/cgroup/cpu,cpuacct rw - cgroup cgroup rw,cpu,cpuacct\n')
    for name, value in {'memory.usage_in_bytes': '400', 'memory.limit_in_bytes': '800', 'memory.failcnt': '3', 'memory.oom_control': 'oom_kill_disable 0\nunder_oom 0\noom_kill 2\n'}.items():
        put(cg, 'memory/docker/a/' + name, value)
    for name, value in {'cpuacct.usage': '123456', 'cpu.cfs_quota_us': '-1', 'cpu.cfs_period_us': '100000'}.items():
        put(cg, 'cpu,cpuacct/docker/a/' + name, value)
    c = snap(rb, linux, docker=True, runner=docker_runner(rb))['containers']['value']['a' * 64]['cgroup']['value']
    assert c['version'] == 1
    assert c['memory_current_bytes'] == 400
    assert c['cpu_usage_ns'] == 123456
    assert c['memory_failcnt'] == 3
    assert c['oom_kill'] == 2
    assert c['cpu_limit_cores'] is None


def report(snapshot, end=100.0):
    return {'schema_version': 1, 'kind': 'sample', 'complete': snapshot['complete'], 'failures': snapshot['failures'], 'started_at': '2026-12-12T00:00:00+00:00', 'ended_at': '2026-12-12T00:00:02+00:00', 'start_monotonic': end - 2, 'end_monotonic': end, 'elapsed_seconds': 2, 'first': snapshot, 'last': snapshot}


def test_compare_same_identity_cpu_and_growth(rb, linux):
    a = snap(rb, linux, docker=True, runner=docker_runner(rb))
    b = copy.deepcopy(a)
    b['host']['memory']['value']['available_bytes'] -= 1024
    b['containers']['value']['a' * 64]['cgroup']['value']['cpu_usage_ns'] += 1000000000
    b['containers']['value']['a' * 64]['cgroup']['value']['oom_kill'] += 1
    result = rb.compare(report(a), report(b, 102.0))
    assert result['elapsed_seconds'] == 2
    assert result['host']['memory']['value']['available_bytes_delta'] == -1024
    c = result['containers']['a' * 64]['value']
    assert c['single_core_percent'] == 50
    assert c['host_capacity_percent'] == 25
    assert c['oom_kill_delta'] == 1
    assert 'leak' not in json.dumps(result)


@pytest.mark.parametrize('mutation,reason', [('boot', 'boot_changed'), ('restart', 'identity_changed'), ('counter', 'counter_reset'), ('missing', 'missing')])
def test_compare_rejects_discontinuities(rb, linux, mutation, reason):
    a = snap(rb, linux, docker=True, runner=docker_runner(rb))
    b = copy.deepcopy(a)
    if mutation == 'boot':
        b['boot_id'] = 'boot-b'
    elif mutation == 'restart':
        b['containers']['value']['a' * 64]['process_start_ticks'] += 1
    elif mutation == 'counter':
        b['containers']['value']['a' * 64]['cgroup']['value']['cpu_usage_ns'] = 1
    else:
        b['containers']['value'] = {}
    result = rb.compare(report(a), report(b, 102.0))
    assert result['containers']['a' * 64]['status'] == reason
    assert result['complete'] is False


@pytest.mark.parametrize('code,reason', [("import time; time.sleep(2)", 'timeout'), ("import sys; sys.stdout.write('x'*10000)", 'output_limit'), ("import sys; sys.stderr.write('SECRET'); sys.exit(2)", 'command_failed')])
def test_bounded_process_hides_stderr(rb, code, reason):
    with pytest.raises(rb.ProbeError) as error:
        timeout = 0.1 if reason == 'timeout' else 3
        rb.run_bounded([sys.executable, '-c', code], timeout=timeout, max_output_bytes=128)
    assert error.value.reason == reason
    assert 'SECRET' not in str(error.value)


@pytest.mark.parametrize('args', [['sample', '--interval', 'nan'], ['sample', '--timeout', 'inf'], ['sample', '--max-output-bytes', '0'], ['sample', '--mount', 'relative'], ['compare', '/no/such', '/no/such']])
def test_cli_invalid_input_has_fixed_error_and_no_traceback(rb, args):
    p = subprocess.run([sys.executable, str(SCRIPT)] + args, capture_output=True, text=True)
    assert p.returncode != 0
    assert p.stdout == ''
    assert 'Traceback' not in p.stderr
    assert len(p.stderr) < 100


def test_stdin_cli_partial_json(rb, linux):
    p = subprocess.run([sys.executable, '-', 'sample', '--interval', '0.001', '--proc-root', str(linux[0]), '--cgroup-root', str(linux[1])], input=SCRIPT.read_text(), capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)['schema_version'] == 1
    assert not json.loads(p.stdout)['complete']
    assert json.loads(p.stdout)['interval']['host_cpu']['status'] == 'no_ticks'
    assert p.stderr == ''


def test_docker_cpu_uses_counter_read_times(rb, linux):
    clock = [0.]
    base = docker_runner(rb)

    def runner(argv, **kwargs):
        clock[0] += 1
        data = base(argv)
        if argv[1] == 'inspect':
            assert '.Name' in argv[3]
            data = json.dumps(dict(json.loads(data), name='/worker', secret='DO_NOT_COPY')).encode()
        return data

    def advance(seconds):
        clock[0] += seconds
        put(linux[1], 'docker/a/cpu.stat', 'usage_usec 3000000\n')
        put(linux[0], 'stat', 'cpu 120 10 40 820 30 10 10 0\ncpu0 0\ncpu1 0\n')

    data = rb.sample(interval=2, sleep=advance, monotonic=lambda: clock[0], docker=True,
                     runner=runner, proc_root=linux[0], cgroup_root=linux[1], mounts=[])
    assert data['complete']
    assert data['last']['containers']['value']['a' * 64]['name'] == 'worker'
    assert 'DO_NOT_COPY' not in json.dumps(data)
    metric = data['interval']['containers']['a' * 64]['value']
    assert metric['elapsed_seconds'] == 4
    assert metric['single_core_percent'] == 50
    assert metric['host_capacity_percent'] == 25


def test_partial_cgroup_retains_other_fields(rb, linux):
    (linux[1] / 'docker/a/memory.events').unlink()
    data = snap(rb, linux, docker=True, runner=docker_runner(rb))
    assert not data['complete']
    group = data['containers']['value']['a' * 64]['cgroup']['value']
    assert group['unavailable']['oom_kill'] == 'missing'
    assert group['oom_kill'] is None
    assert group['cpu_usage_ns'] == 1000000000


def test_compare_cli_marks_mount_replacement(rb, linux, tmp_path):
    first = rb.snapshot(proc_root=linux[0], mounts=[tmp_path])
    last = copy.deepcopy(first)
    last['mounts'][str(tmp_path)]['value']['identity'] = [999]
    files = [tmp_path / name for name in ('first.json', 'last.json')]
    for path, data in zip(files, (report(first), report(last, 104.0))):
        path.write_text(json.dumps(data))
    process = subprocess.run([sys.executable, SCRIPT, 'compare', *files], capture_output=True, check=True)
    result = json.loads(process.stdout)
    assert not result['complete']
    assert result['mounts'][str(tmp_path)]['status'] == 'identity_changed'
    assert result['host']['memory']['status'] == 'ok'


def test_malformed_report_cli_does_not_echo_input(tmp_path):
    path = tmp_path / 'invalid'
    path.write_text('{"kind":"sample","secret":"PRIVATE"}')
    p = subprocess.run([sys.executable, SCRIPT, 'compare', path, path], capture_output=True)
    assert p.returncode and not p.stdout
    assert p.stderr == '参数或输入无效\n'.encode()


def test_stderr_alone_also_bounded(rb):
    with pytest.raises(rb.ProbeError, match='output_limit'):
        rb.run_bounded([sys.executable, '-c', "import os; os.write(2, b'x'*65536)"],
                       timeout=2, max_output_bytes=128)


def test_cpu_rollback_keeps_swap_pages(rb, linux):
    def rollback(seconds):
        put(linux[0], 'stat', 'cpu 200 10 40 850 29 10 10 0\ncpu0 0\ncpu1 0\n')
    data = rb.sample(proc_root=linux[0], sleep=rollback, mounts=[])
    assert not data['complete']
    assert data['interval']['host_cpu']['status'] == 'counter_reset'
    assert data['interval']['swap_pages']['status'] == 'ok'


def test_batch_keeps_survivors_and_optional_metrics(rb, linux):
    ids = [format(i, '064x') for i in range(17)]
    batches = []

    def runner(argv, **kwargs):
        if argv[1] == 'ps':
            return '\n'.join(ids).encode()
        batches.append(argv[4:])
        raw = json.loads(docker_runner(rb)(argv[:4] + ['a' * 64]))
        return b'\n'.join(json.dumps(dict(raw, id=cid)).encode()
                          for cid in argv[4:] if cid != ids[1])

    put(linux[1], 'docker/a/memory.stat', 'anon 2000\nfile 1024\n')
    put(linux[1], 'docker/a/cpu.stat', 'usage_usec 5\nthrottled_usec 2\n')
    data = snap(rb, linux, docker=True, runner=runner)
    assert batches == [ids[:16], ids[16:]]
    assert not data['complete']
    inventory = data['containers']['value']
    assert inventory[ids[1]]['status'] == 'missing'
    for cid in (ids[0], ids[16]):
        optional = inventory[cid]['cgroup']['value']['optional']
        assert optional['anon_bytes']['value'] == 2000
        assert optional['file_bytes']['value'] == 1024
        assert optional['throttled_usec']['value'] == 2
        assert optional['memory_peak_bytes']['status'] == 'missing'


def test_partial_batch_stdout_only(rb):
    code = "import sys; print('valid'); sys.stderr.write('secret'); sys.exit(1)"
    errors = []
    assert rb.run_bounded([sys.executable, '-c', code], 2, 128, on_partial=errors.append) == b'valid\n'
    assert errors == ['command_failed']


def test_partial_comparison_keeps_cpu(rb, linux):
    a = snap(rb, linux, docker=True, runner=docker_runner(rb))
    (linux[1] / 'docker/a/memory.events').unlink()
    b = snap(rb, linux, docker=True, runner=docker_runner(rb))
    result = rb.compare(report(a), report(b, 102.0))
    assert not result['complete']
    record = result['containers']['a' * 64]
    assert record['status'] == 'missing'
    assert record['value']['single_core_percent'] == 0
    assert 'oom_kill_delta' not in record['value']


@pytest.mark.parametrize('mutation', ['count', 'memory', 'time'])
def test_invalid_nested_input(rb, linux, tmp_path, mutation):
    data = report(snap(rb, linux))
    if mutation == 'count':
        data['last']['cpu_count'] = True
    elif mutation == 'memory':
        data['last']['host']['memory']['value']['available_bytes'] = 'oops'
    else:
        data['elapsed_seconds'] = 3
    path = tmp_path / 'bad.json'
    path.write_text(json.dumps(data))
    cmd = subprocess.run([sys.executable, SCRIPT, 'compare', path, path], capture_output=True)
    assert cmd.returncode and not cmd.stdout and cmd.stderr == '参数或输入无效\n'.encode()


def test_hybrid_skips_root_membership(rb, linux):
    proc, cg = linux
    put(proc, '42/cgroup', '0::/\n1:memory:/docker/a\n2:cpu,cpuacct:/docker/a\n')
    put(proc, 'self/mountinfo',
        '30 1 0:29 / /sys/fs/cgroup/unified rw - cgroup2 cgroup rw\n'
        '31 1 0:30 / /sys/fs/cgroup/memory rw - cgroup cgroup rw,memory\n'
        '32 1 0:31 / /sys/fs/cgroup/cpu rw - cgroup cgroup rw,cpu,cpuacct\n')
    paths = rb.group_paths(proc, cg, proc / '42')
    assert '' not in paths
    assert paths['cpuacct'] == cg / 'cpu/docker/a'
    assert paths['memory'] == cg / 'memory/docker/a'


def test_nonzero_inspect_with_every_id_still_partial(rb, linux, monkeypatch):
    ids = ['a' * 64, 'b' * 64]
    raw = json.loads(docker_runner(rb)(['docker', 'inspect', '--format', rb.FORMAT, ids[0]]))
    rows = '\n'.join(json.dumps(dict(raw, id=cid)) for cid in ids)
    popen = subprocess.Popen

    def fake_docker(argv, **kwargs):
        if argv[1] == 'ps':
            code = 'print(%r)' % '\n'.join(ids)
        else:
            code = "import sys; print(%r); sys.stderr.write('SECRET'); sys.exit(1)" % rows
        return popen([sys.executable, '-c', code], **kwargs)

    monkeypatch.setattr(rb.subprocess, 'Popen', fake_docker)
    data = snap(rb, linux, docker=True)
    assert not data['complete']
    assert data['failures'] == [{'field': 'docker.inspect', 'reason': 'command_failed'}]
    assert 'SECRET' not in json.dumps(data)
    for cid in ids:
        assert data['containers']['value'][cid]['cgroup']['value']['cpu_usage_ns'] == 1000000000
