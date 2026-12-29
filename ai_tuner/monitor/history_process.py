"""月报刷新与只读历史证据使用两个串行进程。父进程持有审批核验与通知职责。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import sys

if __name__ != "__main__":
    import asyncpg

_LOG = logging.getLogger(__name__)
_MAX_MESSAGE = 64 * 1024
_MIB = 1024 * 1024
_GROUP = Path('/sys/fs/cgroup')
_KEYS = ('account_id', 'start_ms', 'end_ms', 'coverage_complete', 'source_id')


class WorkerFailed(RuntimeError):
    """只传递固定错误码，不公开数据库参数或原始证据。"""


class _Reader:
    def __init__(self, connection):
        self._connection = connection

    async def fetch_all(self, query, *args):
        # 外层只读 RR 中使用保存点。证据读取器会将缺表等错误转换成不可用，
        # 必须先回滚失败语句，避免下一项读取继承 aborted 状态。
        async with self._connection.transaction():
            return [dict(row) for row in await self._connection.fetch(query, *args)]

    async def consume_readonly(self, query, *args, consume):
        async for row in self._connection.cursor(query, *args, prefetch=128):
            consume(row)


def _server(name):
    return dict(application_name=name, statement_timeout='300000', lock_timeout='10000',
                idle_in_transaction_session_timeout='300000')


async def read_once(database, window, capital_reader, activity_reader):
    connection = await asyncpg.connect(**database, server_settings={
        **_server('ai_shadow_reader'), 'default_transaction_read_only': 'on',
    })
    try:
        db = _Reader(connection)
        args = db, window['account_id'], window['start_ms'], window['end_ms'], tuple(window['strategies'])
        reply = {'window': window}
        async with connection.transaction(isolation='repeatable_read', readonly=True):
            if 'report_id' in window:
                from shared.accounting.income_integrity import require_income_integrity
                from shared.accounting.published_report import REPORT_VERSION
                await require_income_integrity(connection, window['account_id'])
                active = await connection.fetchval("""
                    SELECT report_id FROM trading.ledger_report_active
                    WHERE account_id=$1 AND asset='USDT' AND window_key=$2
                    AND report_version=$3 AND end_ms=$4""",
                    window['account_id'], f"monthly:{window['start_ms']}",
                    REPORT_VERSION+'-derived-v1', window['end_ms'])
                if active != window['report_id']:
                    raise WorkerFailed('report_changed')
            for key, reader, field in [('capital', capital_reader, 'average_capital_usdt'),
                                       ('activity', activity_reader, 'owned_entry_fills')]:
                result = await reader(*args)
                reply[key] = {sid: {k: row.get(k) for k in (*_KEYS, field)}
                              for sid, row in result.items()}
        return reply
    finally:
        await connection.close()


async def publish_once(database, window):
    """只在月报进程调用原有发布事务，按参与策略裁剪传给父进程的副本。"""
    from shared.accounting.published_report import read_published_report
    pool = await asyncpg.create_pool(**database, min_size=1, max_size=1,
                                     server_settings=_server('ai_shadow_monthly'))
    try:
        full = await read_published_report(
            SimpleNamespace(pool=pool), window['account_id'], window['start_ms'], window['end_ms'],
            f"monthly:{window['start_ms']}", current=False, include_derived_attribution=True)
        report = {k: full[k] for k in (
            'account_id', 'start_ms', 'end_ms', 'requested_end_ms', 'window_key', 'report_version',
            'account_coverage_complete', 'strategy_attribution_complete', 'report_id',
            'publication_status', 'refresh_error')}
        totals = full.get('by_strategy') or {}
        report['by_strategy'] = {sid: {'net_usdt': totals[sid].get('net_usdt')}
                                 for sid in window['strategies'] if sid in totals}
        return dict(window=window, report=report)
    finally:
        await pool.close()


def verify_report(response, window):
    from shared.accounting.published_report import REPORT_VERSION
    report = response.get('report') if isinstance(response, dict) else None
    if (not isinstance(report, dict) or response.get('window') != window
            or any(type(report.get(k)) is not type(window[k]) or report[k] != window[k]
                   for k in ('account_id', 'start_ms', 'end_ms'))
            or report.get('requested_end_ms') != window['end_ms']
            or report.get('window_key') != f"monthly:{window['start_ms']}"
            or report.get('report_version') != REPORT_VERSION+'-derived-v1'
            or report.get('publication_status') != 'published'
            or report.get('account_coverage_complete') is not True
            or report.get('refresh_error', 'missing') is not None
            or not isinstance(report.get('report_id'), str) or not report['report_id']):
        raise WorkerFailed('income_report_unverified')
    return report


async def monthly_inputs(db, window, config):
    _validate(config)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + config['timeout_seconds']
    from ai_tuner.allocation.activity_evidence import activity_reader_slot
    async with activity_reader_slot(deadline=deadline) as acquired:
        if not acquired:
            raise WorkerFailed('activity_reader_busy')
        return await _monthly_locked(db, window, config, deadline)


async def _monthly_locked(db, window, config, deadline):
    try:
        report = await run_worker(db, window, config, publish=True, deadline=deadline)
    except WorkerFailed as exc:
        if str(exc) in ('income_report_unverified', 'input_limit', 'headroom'):
            raise
        raise WorkerFailed('publication_unknown:' + str(exc)) from None
    except Exception:
        raise WorkerFailed('publication_unknown') from None
    capital, activity = await run_worker(db, dict(window, report_id=report['report_id']),
                                         config, deadline=deadline)
    return report, capital, activity


def _headroom(group, config):
    """Reserve space for the scheduler and pages that can fault back in."""
    try:
        if not (group / 'memory.max').is_file():
            return None
        limit = (group / 'memory.max').read_text().strip()
        if limit == 'max':
            return None
        current = int((group / 'memory.current').read_text())
        try:
            swapped = int((group / 'memory.swap.current').read_text())
        except FileNotFoundError:
            swapped = 0
        if min(current, swapped) < 0:
            raise WorkerFailed('memory_counter')
        return int(limit) - current - swapped - config['reserve_mib'] * _MIB
    except (OSError, ValueError) as exc:
        raise WorkerFailed('memory_counter') from exc


def _pressure(pid, config):
    try:
        available = _headroom(_GROUP, config)
    except WorkerFailed:
        return True
    if available is not None and available <= 0:
        return True
    if pid and sys.platform == 'linux':
        try:
            pages = int(Path(f'/proc/{pid}/statm').read_text().split()[1])
            return pages * os.sysconf('SC_PAGE_SIZE') >= config['max_worker_mib'] * _MIB
        except (FileNotFoundError, ProcessLookupError):
            # 已退出时仍由父进程检查退出状态及返回值。
            pass
    return False


def _verified(response, window):
    if not isinstance(response, dict) or response.get('window') != window:
        raise WorkerFailed('window')
    for name in ('capital', 'activity'):
        rows = response.get(name)
        if not isinstance(rows, dict) or set(rows) != set(window['strategies']):
            raise WorkerFailed('strategies')
        for row in rows.values():
            if (not isinstance(row, dict) or type(row.get('coverage_complete')) is not bool
                    or any(type(row.get(k)) is not type(window[k]) or row[k] != window[k]
                           for k in ('account_id', 'start_ms', 'end_ms'))):
                raise WorkerFailed('identity')
    return response['capital'], response['activity']


async def _exchange(proc, request):
    proc.stdin.write(request)
    await proc.stdin.drain()
    proc.stdin.close()
    data = bytearray()
    while block := await proc.stdout.read(8192):
        data.extend(block)
        if len(data) > _MAX_MESSAGE:
            raise WorkerFailed('output_limit')
    if await proc.wait() != 0:
        raise WorkerFailed('process_exit')
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise WorkerFailed('protocol') from None


async def _finish(task):
    """重复取消也要等子进程句柄交接和清理完成。"""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    return task.result(), cancelled


async def _reap(proc, task):
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    else:
        proc.stdin.close()
    # 发送超大回复时管道可能已暂停，排空后 wait 才会返回。
    while await proc.stdout.read(8192):
        pass
    await proc.wait()


def _validate(config):
    if not isinstance(config, dict) or any(type(config.get(k)) is not int or config[k] <= 0
            for k in ('timeout_seconds', 'reserve_mib', 'max_worker_mib', 'poll_ms')):
        raise WorkerFailed('configuration')


async def run_worker(db, window, config, *, publish=False, deadline=None):
    _validate(config)
    loop = asyncio.get_running_loop()
    started = loop.time()
    if deadline is None:
        deadline = started + config['timeout_seconds']
    if started >= deadline:
        raise WorkerFailed('timeout')
    if _pressure(None, config):
        raise WorkerFailed('headroom')
    database = dict(host=db.host, port=db.port, database=db.database, user=db.user, password=db._password)
    request = json.dumps(dict(database=database, window=window, publish=publish,
                              limits=config), allow_nan=False).encode()
    if len(request) > _MAX_MESSAGE:
        raise WorkerFailed('input_limit')
    env = {key: os.environ[key] for key in ('TRADE_ACCOUNT_ID', 'BINANCE_CLASSIC_CUTOVER_MS', 'TZ')
           if key in os.environ}
    if not publish and 'AI_HRS_PREFIX_CACHE_DIR' in os.environ:
        env['AI_HRS_PREFIX_CACHE_DIR'] = os.environ['AI_HRS_PREFIX_CACHE_DIR']
    env.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
    # 命令行和环境都不放连接口令。只允许固定的本模块入口。
    spawning = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, '-I', '-B', str(Path(__file__).resolve()), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL))
    proc, cancelled = await _finish(spawning)
    task = None
    peak_bytes = cpu_seconds = None
    outcome = 'interrupted'
    try:
        if cancelled:
            raise asyncio.CancelledError
        if loop.time() >= deadline:
            raise WorkerFailed('timeout')
        task = asyncio.create_task(_exchange(proc, request))
        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise WorkerFailed('timeout')
            if _pressure(proc.pid, config):
                raise WorkerFailed('memory_pressure')
            await asyncio.wait([task], timeout=min(remaining, config['poll_ms']/1000))
        if loop.time() >= deadline:
            raise WorkerFailed('timeout')
        response = task.result()
        reply = (verify_report if publish else _verified)(response, window)
        if type(response.get('peak_bytes')) is int and type(response.get('cpu_seconds')) is float:
            peak_bytes, cpu_seconds = response['peak_bytes'], response['cpu_seconds']
        outcome = 'complete'
        return reply
    except WorkerFailed as exc:
        outcome = str(exc)
        raise
    finally:
        cleanup = asyncio.create_task(_reap(proc, task))
        try:
            _, interrupted = await _finish(cleanup)
            if interrupted:
                raise asyncio.CancelledError
        finally:
            _LOG.info('月度子进程结束 publish=%s pid=%s result=%s elapsed=%.3f peak_bytes=%s cpu_seconds=%s',
                      publish, proc.pid, outcome, loop.time()-started, peak_bytes, cpu_seconds)


def _address_budget(config, inherited, group):
    _validate(config)
    caps = [config['max_worker_mib'] * _MIB]
    caps.extend(limit for limit in inherited if limit >= 0)
    available = _headroom(group, config)
    if available is not None:
        caps.append(available)
    if min(caps) <= 0:
        raise WorkerFailed('headroom')
    return min(caps)


def _limit_child(config):
    # Linux virtual address ceiling catches allocation bursts between RSS polls.
    # Never run in the scheduler. The child is disposable and cannot raise its cap.
    if sys.platform != 'linux':
        return
    import resource
    limits = resource.getrlimit(resource.RLIMIT_AS)
    cap = _address_budget(config, limits, _GROUP)
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))


def _main():
    global asyncpg
    # 隔离解释器不使用调用目录或 PYTHONPATH，业务库打印不得污染协议。
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    with contextlib.redirect_stdout(sys.stderr):
        raw = sys.stdin.buffer.read(_MAX_MESSAGE + 1)
        if len(raw) > _MAX_MESSAGE:
            return 2
        args = json.loads(raw)
        _limit_child(args['limits'])
        import asyncpg
        from ai_tuner.allocation.activity_evidence import read_activity_evidence
        from ai_tuner.allocation.capital_evidence import read_capital_evidence
        if args['publish'] is True:
            reply = asyncio.run(publish_once(args['database'], args['window']))
        else:
            reply = asyncio.run(read_once(args['database'], args['window'],
                                          read_capital_evidence, read_activity_evidence))
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        reply['peak_bytes'] = usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
        reply['cpu_seconds'] = round(usage.ru_utime + usage.ru_stime, 6)
        payload = json.dumps(reply, default=str, allow_nan=False).encode()
    if len(payload) > _MAX_MESSAGE:
        return 2
    sys.stdout.buffer.write(payload)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(_main())
    except Exception:
        sys.exit(1)
