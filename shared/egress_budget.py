"""同出口 REST 读请求预算。仅依赖标准库，允许行情镜像独立复制。

本地扣费按桶内最后一笔保留完整一分钟。交易所回报保守保留整秒桶。保护和交易写
不等待该库。其响应中的实际权重与禁令也会反馈给读请求。
"""
from __future__ import annotations

import asyncio
from asyncio import CancelledError, get_running_loop
from contextlib import closing, contextmanager
from contextvars import ContextVar, copy_context
import logging
import math
import os
from pathlib import Path
import sqlite3
from threading import BoundedSemaphore, Event, Lock
from concurrent.futures import ThreadPoolExecutor
import time
from uuid import UUID

ENV = 'BINANCE_EGRESS_BUDGET_DB'
WINDOW = 60
_GUARD = Lock()
_ADMIT_LOCK = Lock()
_LOCAL_QUEUE_SECONDS = .5
# Facts and preflight checks outside HTTP dispatch can tolerate a CPU burst.
# Do not extend the AI dispatch lock, the HTTP timeout or any cycle deadline.
_OFF_DISPATCH_SECONDS = 1.5


def _check_pool():
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="egress-check")


def _dispatch_pool():
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="egress-admit"), BoundedSemaphore(8)


_CHECKS = _check_pool()
_DISPATCH, _SLOTS = _dispatch_pool()


def _reset_admission_lock():
    global _ADMIT_LOCK, _CHECKS, _DISPATCH, _SLOTS
    _DISPATCH, _SLOTS = _dispatch_pool()
    _CHECKS = _check_pool()
    _ADMIT_LOCK = Lock()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_admission_lock)

# 单写线程聚合同一次响应的权重与正文禁令，避免无界线程队列和零等待自争锁。
_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix='egress-report')
_PENDING = {}
_BUFFER = {}
_BUSY_SECONDS = 0.1
_FLUSH_SECONDS = 0.5
_LOCAL_UNTIL = {}
_LOG = logging.getLogger(__name__)


_ATTRIBUTION = ContextVar('main_income_attribution', default=False)
FOUR_LIMIT = 1800
NATIVE_RESERVE = 200
ATTRIBUTION_RESERVE = 500
# Two 30s batches of four income streams and thirteen fills, plus overlap.
FACTS_RESERVE = 500
_FACTS = ContextVar('continuous_classic_facts', default=False)


@contextmanager
def continuous_facts(account):
    token = _FACTS.set(account == 'default' and os.environ.get('TRADING_PORTFOLIO') == 'four-v1')
    try:
        yield
    finally:
        _FACTS.reset(token)


class _PreflightWait:
    # asyncio.wait_for creates child tasks. All batches share this one allowance.
    def __init__(self, deadline):
        self.deadline = deadline
        self.remaining = 3.0


_EARLIER = ContextVar('nested_attribution_deadline', default=math.inf)
_PREFLIGHT = ContextVar('main_preflight_wait', default=None)


@contextmanager
def main_attribution(*, deadline=None):
    token = _ATTRIBUTION.set(True)
    parent = _PREFLIGHT.get()
    budget = _PREFLIGHT.set(parent if parent is not None or deadline is None
                            else _PreflightWait(deadline))
    earlier = _EARLIER.get()
    bound = _EARLIER.set(min(earlier, deadline) if deadline is not None else earlier)
    try:
        yield
    finally:
        _EARLIER.reset(bound)
        _PREFLIGHT.reset(budget)
        _ATTRIBUTION.reset(token)


_NATIVE = ContextVar('native_risk_sample',default=False)


@contextmanager
def native_sampling():
    """包括本次新建的身份核验客户端，退出后不影响影子任务。"""
    token = _NATIVE.set(True)
    try:
        yield
    finally:
        _NATIVE.reset(token)


class Deferred(RuntimeError):
    """尚未发送，只允许下一调度周期重新评估。"""
    retryable = False
    before_transport = True


class _AdmissionQueueTimeout(Deferred):
    """The worker did not reach SQLite. No debit or dispatch took place."""


class _Capacity(Deferred):
    """No ban or storage error, but the estimated cost exceeds headroom."""


class _Boundary(_Capacity):
    """Internal hint, never authorization to send."""
    def __init__(self, expires):
        super().__init__('共享额度仍包含上一分钟的边界秒')
        self.expires = expires


def _clock_id():
    boot = UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    # Separate container namespaces can have exactly the same monotonic clock.
    rows = [line.split() for line in Path('/proc/self/timens_offsets').read_text().splitlines()]
    offsets = [(int(sec), int(ns)) for name, sec, ns in rows if name == 'monotonic']
    if len(offsets) != 1 or not 0 <= offsets[0][1] < 1_000_000_000:
        raise ValueError('invalid monotonic offset')
    return f'{boot}/monotonic/{offsets[0][0]}/{offsets[0][1]}'


def _now():
    return time.monotonic()


def _open(path):
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError('共享配额库路径无效')
    db = sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=_BUSY_SECONDS)
    db.execute('PRAGMA trusted_schema=OFF')
    return db


def _policy(limit, reserve):
    if type(limit) is not int or type(reserve) is not int or not 0 < reserve < limit:
        raise ValueError('需要配置正数限额和小于限额的采样预留')


def initialize_four(path):
    initialize(path, limit=FOUR_LIMIT, reserve=NATIVE_RESERVE, _version=3)


def provision_four(directory, gid):
    # Never chmod an existing path or reset a running policy.
    if (not directory.is_absolute() or directory.resolve() != directory or
            type(gid) is not int or gid <= 0):
        raise ValueError('dedicated absolute directory and non-root group required')
    directory.mkdir(mode=0o700)
    db = directory / 'egress.db'
    initialize_four(db)
    os.chown(db, -1, gid)
    db.chmod(0o660)
    os.chown(directory, -1, gid)
    directory.chmod(0o2770)


def initialize(path, *, limit, reserve, _version=1):
    """仅限显式离线创建，禁止在运行中初始化或自动重置。"""
    _policy(limit, reserve)
    if not path.is_absolute():
        raise ValueError('必须使用绝对路径')
    clock = _clock_id()
    os.close(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600))
    with closing(_open(path)) as db, db:
        if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
            raise ValueError('需要支持本地 WAL')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE policy(version INTEGER, clock TEXT, ceiling INTEGER, '
                   'reserve INTEGER, blocked REAL)')
        db.execute('INSERT INTO policy VALUES(?,?,?,?,0)', (_version, clock, limit, reserve))
        if _version in (2, 3):
            db.execute('CREATE TABLE lanes(second INTEGER PRIMARY KEY, facts INTEGER NOT NULL, '
                       'attribution INTEGER NOT NULL)')
        extra = ', last_charge REAL NOT NULL' if _version == 3 else ''
        db.execute('CREATE TABLE usage(second INTEGER PRIMARY KEY, cost INTEGER NOT NULL, '
                   f'reported INTEGER NOT NULL{extra})')


# wall-clock 偏移（time.time() - time.monotonic()）上次观测值，用于检测跳变并回退旧公式。
# 模块级单值：同一进程内只有一个时钟命名空间，且 _update 在写线程串行执行。
_LAST_OFF = None


def _update(path, cost, priority, report=0, until=0, *, check_only=False):
    global _LAST_OFF
    clock = _clock_id()
    with closing(_open(path)) as db, db:
        if db.execute('PRAGMA journal_mode').fetchone() != ('wal',):
            raise ValueError('共享时钟日志模式异常')
        # A preflight is advisory only. WAL readers use one snapshot without
        # competing for the writer slot. Every debit still rechecks atomically.
        if check_only:
            db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN' if check_only else 'BEGIN IMMEDIATE')
        [(version, identity, limit, reserved, blocked)] = db.execute(
            'SELECT * FROM policy LIMIT 2').fetchall()
        _policy(limit, reserved)
        if version == 1 and identity != clock:
            # Pre-migration databases are still bound to the original namespace.
            clock = str(UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip())) + '/' + os.readlink('/proc/self/ns/time')
        if path == Path('/run/trading-budget/egress.db') and version not in (2, 3):
            raise ValueError('shared mount requires the four-v1 policy')
        if version in (2, 3) and (limit, reserved) != (FOUR_LIMIT, NATIVE_RESERVE):
            raise ValueError('four-v1 budget policy mismatch')
        if (version not in (1, 2, 3) or identity != clock or type(blocked) is not float
                or not math.isfinite(blocked) or blocked < 0):
            raise ValueError('共享时钟身份或禁令异常')
        now = _now()
        stamp = int(now)
        first_second = stamp - WINDOW
        if not check_only:
            db.execute('DELETE FROM usage WHERE second < ?', (first_second,))
        rows = db.execute('SELECT * FROM usage WHERE second >= ? ORDER BY second DESC LIMIT ?',
                          (first_second, WINDOW+2)).fetchall()
        boundary_expiry = stamp + 1
        if version == 3:
            # A row with an exchange observation always retains its whole
            # boundary second. Never infer the exchange clock from a debit.
            for second, used, reported, last in rows:
                if (type(second) is not int or second > stamp or type(last) is not float
                        or not math.isfinite(last) or not second <= last < second + 1
                        or last > now or type(used) is not int or type(reported) is not int
                        or min(used, reported) < 0):
                    raise ValueError('invalid local charge timestamp or usage')
            # Timing hint only. A reported bucket must retain its entire second.
            expiry = {sec: (sec + 1 if report_weight else last) + WINDOW
                      for sec, _, report_weight, last in rows}
            oldest_charge = rows[-1][3] if rows else None
            rows = [row[:3] for row in rows]
            if rows and rows[-1][0] == stamp-WINDOW and rows[-1][2] == 0:
                boundary_expiry = oldest_charge + WINDOW
                if now >= boundary_expiry:
                    first_second += 1
                    if not check_only:
                        db.execute('DELETE FROM usage WHERE second=?', (stamp-WINDOW,))
                    rows.pop()
        local = peak = 0
        R = s_R = 0
        for second, used, reported in rows:
            if second > stamp or type(used) is not int or type(reported) is not int or min(used,reported) < 0:
                raise ValueError('共享消耗记录异常')
            # 同秒内无法判明回报先后，保守计入同秒本地预留。
            local += used
            peak = max(peak, local + reported)
            # rows 为 ORDER BY second DESC 降序：reported>0 的首行即「最新」一条回报。
            # 仅在 s_R 未赋值时取一次，避免被更旧的高 reported 覆盖（跨分钟时旧分钟
            # 的高回报会放大 estimate，误判 _Capacity/_Boundary 并让路配额）。
            if reported > 0 and s_R == 0:
                R, s_R = reported, second
        # Patch A：滚动 60 秒上界估算（取代旧 peak 通胀）。
        # 语义：固定分钟窗 ⊆ 滚动 60 秒窗，守住滚动窗即守住 429 风险；
        # 前提是「本 IP 全部流量都记入本库，外流量由 R 残差兜住」。
        # estimate = A + max(0, R - L_le)，其中：
        #   A    = 最近 60 秒本地扣费合计（沿用 local 累加，不分段）
        #   R    = 最新一条 reported>0 的交易所回报值
        #   s_R  = 该回报对应的秒（monotonic 域）
        #   L_le = [分钟起点-1s, s_R) 区间内本地扣费合计（严格不含 s_R 行）
        # 不使用常数余量：判定与借记在本事务（BEGIN IMMEDIATE）内原子完成，真实请求
        # 没有「准入→派发」的竞争窗口可被别的请求抢占；check_only 与实际借记之间
        # 确有间隔，但 NATIVE_RESERVE=200 远大于可观测的竞争超发，无需额外常数。
        # 数学安全性不依赖该常数：estimate 恒 >= max(A, R)，而 A 即滚动 60 秒本地
        # 用量本身（oracle），故上界性质与 estimate >= R 同时成立。
        #
        # 为什么 L_le 严格不含 s_R 行：usage 表同秒合并（cost 累加、reported 取 max），
        # R 观测后若同秒又有本地扣费，s_R 行的 used 会被更新成「R 之后的本地」。
        # 若把这行 used 从 R 里减，就错误扣减了 R 不含的后续本地，estimate 沦为下界。
        # 保守上界：s_R 行的 used 全部计入 A（本地），不从 R 减。
        #
        # off 严格用真实墙钟与真实单调钟之差，不随 _now() 的测试 mock 漂移：
        # 生产中 _now()=time.monotonic()，off 与「monotonic 域的 second」同源；
        # 测试 mock _now() 只改变 second 所在的单调轴，不应被误判为墙钟跳变。
        off = time.time() - time.monotonic()
        if _LAST_OFF is None or abs(off - _LAST_OFF) <= 1.0:
            # R 是交易所固定分钟桶内的已用权重快照；必须按 s_R 所在的分钟桶
            # 扣减同桶本地扣费，不能按 now 的分钟桶扣减。跨分钟边界时最新回报
            # 往往仍来自上一分钟（s_R < 当前分钟起点），若按当前分钟扣会得到
            # L_le=0，把上一分钟的 R 与本地上分钟扣费重复相加，触发整系统
            # 本地误让路（直到新请求刷新回报，形成死锁）。按 s_R 桶扣减既避免
            # 重复累计，又保持 estimate >= max(A, R) 的安全下界。
            report_bucket = ((s_R + off) // 60) * 60 - off - 1 if s_R else now
            L_le = sum(used for second, used, reported in rows
                       if s_R > second >= report_bucket)
            estimate = local + max(0, R - L_le)
        else:
            # wall clock 跳变 >1s：回退旧公式，不得下调安全性
            estimate = peak
        _LAST_OFF = off
        # asyncio.to_thread propagates both contexts, including temporary UID reads.
        headroom = 0 if priority else reserved
        if version in (2, 3):
            if not check_only:
                db.execute('DELETE FROM lanes WHERE second < ?', (first_second,))
            facts, attr = db.execute(
                'SELECT coalesce(sum(facts),0),coalesce(sum(attribution),0) FROM lanes WHERE second >= ?',
                (first_second,)).fetchone()
            if (type(facts) is not int or type(attr) is not int or min(facts, attr) < 0
                    or facts + attr > local):
                raise ValueError('invalid reserved lane accounting')
            # Deduct only unspent reservations. An already counted read must
            # not freeze the same capacity a second time in the rolling window.
            if not priority and not _ATTRIBUTION.get():
                headroom += max(0, ATTRIBUTION_RESERVE - attr)
                if not _FACTS.get():
                    headroom += max(0, FACTS_RESERVE - facts)
        # 判定用滚动 60 秒上界 estimate（而非旧 peak）。旧 peak 把同一 R
        # 在多秒间 max 保留，导致估算随秒数翻倍（实测最高 3.9 倍通胀）。
        # estimate 见上方注释：固定分钟窗 ⊆ 滚动窗，守住滚动即守住 429。
        if cost and (now < blocked or estimate + cost > limit - headroom):
            if (version == 3 and now >= blocked and not priority and not _NATIVE.get()
                    and check_only and _ATTRIBUTION.get() and _PREFLIGHT.get() is not None
                    and os.environ.get('TRADING_PORTFOLIO') == 'four-v1'):
                for sec, used, observed in reversed(rows):
                    if used or observed:
                        if 0 < expiry[sec] - now <= 3:
                            raise _Boundary(expiry[sec])
                        break
                raise _Capacity('归因预检可用额度不足')
            if (version in (2, 3) and now >= blocked and not priority and not _NATIVE.get()
                    and os.environ.get('TRADING_PORTFOLIO') == 'four-v1'
                    and ((_ATTRIBUTION.get() and check_only) or (_FACTS.get() and not _ATTRIBUTION.get()))
                    and rows and rows[-1][0] == stamp-WINDOW and any(rows[-1][1:])):
                raise _Boundary(boundary_expiry)
            if now >= blocked:
                raise _Capacity('共享出口额度不足或仍在冷却')
            raise Deferred('共享出口额度不足或仍在冷却')
        if check_only:
            return
        if version in (2, 3) and cost and not priority and (_ATTRIBUTION.get() or _FACTS.get()):
            db.execute('INSERT INTO lanes VALUES(?,?,?) ON CONFLICT(second) DO UPDATE SET '
                       'facts=facts+excluded.facts, attribution=attribution+excluded.attribution',
                       (stamp, 0 if _ATTRIBUTION.get() else cost, cost if _ATTRIBUTION.get() else 0))
        if version == 3:
            db.execute('INSERT INTO usage VALUES(?,?,?,?) ON CONFLICT(second) DO UPDATE SET '
                       'cost=cost+excluded.cost, reported=max(reported,excluded.reported), '
                       'last_charge=CASE WHEN excluded.cost>0 THEN excluded.last_charge ELSE last_charge END',
                       (stamp, cost, report, now))
        else:
            db.execute('INSERT INTO usage VALUES(?,?,?) ON CONFLICT(second) DO UPDATE SET '
                       'cost=cost+excluded.cost, reported=max(reported,excluded.reported)',
                       (stamp, cost, report))
        if until > blocked:
            db.execute('UPDATE policy SET blocked=?', (until,))


_ENDPOINT_WEIGHTS = {
    # 现货与 SAPI 必须按完整路径区分，不能与合约 account 共用末段名称：
    '/api/v3/time': 1,
    '/api/v3/account': 20,
    '/sapi/v1/account/info': 1,
    '/sapi/v1/account/apiRestrictions': 1,
    '/fapi/v1/time': 1,
    '/fapi/v1/exchangeInfo': 1,
    '/fapi/v1/price': 1,
    '/fapi/v1/premiumIndex': 1,
    '/fapi/v1/accountConfig': 5,
    '/fapi/v1/symbolConfig': 5,
    '/fapi/v1/positionRisk': 5,
    '/fapi/v2/positionRisk': 5,
    '/fapi/v3/positionRisk': 5,
    '/fapi/v1/account': 5,
    '/fapi/v2/account': 5,
    '/fapi/v3/account': 5,
    '/fapi/v1/balance': 5,
    '/fapi/v2/balance': 5,
    '/fapi/v3/balance': 5,
    '/fapi/v1/allOrders': 5,
    '/fapi/v1/userTrades': 5,
    '/fapi/v1/order': 1,
    '/fapi/v1/algoOrder': 1,
    '/fapi/v1/income': 30,
    '/fapi/v1/positionSide/dual': 30,
    '/fapi/v1/aggTrades': 20,
    '/fapi/v1/listenKey': 1,
    '/papi/v1/listenKey': 1,
    '/fapi/v1/fundingRate': 1,
    '/fapi/v1/fundingInfo': 1,
    '/fapi/v1/openInterest': 1,
    '/fapi/v1/leverage': 1,
}


def weight(name, *, scoped=False, endpoint=None, params=None):
    """按完整接口路径分类估算权重；未知端点保留保守兜底 40。"""
    path = endpoint or (name if name.startswith('/') else None)
    if path:
        base = path.rstrip('/')
        leaf = base.rsplit('/', 1)[-1]
        if base in ('/fapi/v1/openOrders', '/fapi/v1/openAlgoOrders'):
            return 1 if scoped else 40
        if base == '/fapi/v1/allAlgoOrders':
            return 5 if scoped else 40
        if base == '/fapi/v1/klines':
            try:
                limit = int((params or {}).get('limit', 500) or 500)
            except (TypeError, ValueError):
                limit = 500
            if limit <= 100:
                return 1
            if limit <= 500:
                return 2
            if limit <= 1000:
                return 5
            return 10
        if base in _ENDPOINT_WEIGHTS:
            return _ENDPOINT_WEIGHTS[base]
        name = leaf
    if name in ('openOrders', 'openAlgoOrders'):
        return 1 if scoped else 40
    if name in ('income', 'dual'):
        return 30
    if name in ('allOrders', 'userTrades', 'account', 'balance',
                'positionRisk', 'accountConfig', 'symbolConfig'):
        return 5
    if name in ('time', 'price', 'exchangeInfo', 'premiumIndex'):
        return 1
    if name == 'aggTrades':
        return 20
    if name in ('info', 'apiRestrictions'):
        return 1
    return 40


async def admit(cost, *, priority=False):
    await _admission(cost, priority, False)


def attribution_active():
    return _ATTRIBUTION.get() and ENV in os.environ


async def check_attribution_window(symbol_count, window_count):
    """Budget estimate only. Actual requests are always admitted separately."""
    if not attribution_active() or not symbol_count:
        return
    await _admission(5 + 5 * symbol_count * (1 + window_count), False, True)


_CHECK_UNTIL = ContextVar('attribution_check_until', default=math.inf)


async def _preflight_once(cost, priority, stop):
    wait = _PREFLIGHT.get()
    if (priority or _NATIVE.get() or wait is None or not attribution_active()
            or os.environ.get('TRADING_PORTFOLIO') != 'four-v1'):
        return await _admit_once(cost, priority, True)
    stop = min(stop, wait.deadline, _EARLIER.get())
    if time.monotonic() >= stop:
        raise Deferred('归因预检已过期')
    token = _CHECK_UNTIL.set(stop)
    try:
        try:
            await _admit_once(cost, False, True)
        except _AdmissionQueueTimeout:
            # Reserve before yielding so parallel/nested checks cannot spend twice.
            now = time.monotonic()
            allowance = min(_OFF_DISPATCH_SECONDS, wait.remaining, stop - now)
            if allowance <= 0:
                raise
            wait.remaining -= allowance
            _CHECK_UNTIL.set(now + allowance)
            await _admit_once(cost, False, True)
        if time.monotonic() >= _CHECK_UNTIL.get():
            raise Deferred('归因预检已过期')
    except _Capacity as exc:
        if time.monotonic() >= _CHECK_UNTIL.get():
            raise Deferred('归因预检已过期') from exc
        raise
    finally:
        _CHECK_UNTIL.reset(token)


async def plan_attribution_window(symbol_count, window_count):
    """Return windows per symbol for batch checks, or zero for a full preflight."""
    try:
        if _PREFLIGHT.get() is not None and attribution_active() and symbol_count:
            # Prefer the smaller batches before spending any wait allowance.
            await _preflight_once(5 + 5 * symbol_count * (1 + window_count), False, math.inf)
        else:
            await check_attribution_window(symbol_count, window_count)
    except _Capacity:
        if os.environ.get('TRADING_PORTFOLIO') != 'four-v1' or not attribution_active():
            raise
        # No debit. The next batch covers positions only. Never catch a ban,
        # a storage failure, cancellation or a rejected individual GET here.
        await _admission(5 + 5 * symbol_count, False, True)
        return window_count
    return 0


async def check_link_batch(windows):
    if not attribution_active() or type(windows) is not int or windows < 1:
        raise Deferred('归因分批上下文不完整')
    await _admission(5 * windows, False, True)


async def check_attribution_start(deadline):
    # Initial identity reads. Only smooth a boundary, never reject a smaller
    # actual batch just because the 86-weight estimate does not fit.
    if not attribution_active():
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Deferred('归因预检已过期')
    try:
        await asyncio.wait_for(_admission(86, False, True, deadline=deadline), remaining)
    except asyncio.TimeoutError as exc:
        raise Deferred('归因预检超时') from exc
    except _Capacity:
        # Only an estimate. Individual GETs still perform full admission.
        return


async def _wait_boundary(boundary, deadline):
    delay = max(0., boundary.expires - _now()) + .005
    if delay > 1.1 or (deadline is not None and time.monotonic()+delay >= deadline):
        raise Deferred('边界等待超过可用时间')
    await asyncio.sleep(delay)


async def _admission(cost, priority, check_only, *, deadline=None):
    wait = _PREFLIGHT.get() if check_only and _ATTRIBUTION.get() else None
    if wait is not None and os.environ.get('TRADING_PORTFOLIO') == 'four-v1':
        stop = min(wait.deadline, deadline) if deadline is not None else wait.deadline
        stop = min(stop, _EARLIER.get())
        while True:
            if time.monotonic() >= stop:
                raise Deferred('归因预检已过期')
            try:
                return await _preflight_once(cost, priority, stop)
            except _Boundary as boundary:
                delay = max(0., boundary.expires - _now()) + .005
                if delay > wait.remaining or time.monotonic() + delay >= stop:
                    raise Deferred('归因预检等待超过可用时间')
                wait.remaining -= delay
                await asyncio.sleep(delay)
    try:
        await _admit_once(cost, priority, check_only)
    except _Boundary as boundary:
        # No SQLite transaction or dispatch lock held. Never retry a GET.
        await _wait_boundary(boundary, deadline)
        await _admit_once(cost, priority, check_only)


def _serialized_admit(path, cost, priority, check_only, cancelled, deadline):
    # Serialize local SQLite writers in the worker, not on the event loop.
    # A cancelled caller cannot release this lock while SQLite is still busy.
    entered = time.monotonic()
    remaining = deadline - entered
    if remaining <= 0 or not _ADMIT_LOCK.acquire(timeout=remaining):
        _LOG.warning('budget queue timeout preflight=%s cost=%s stage=%s lock_ms=%d',
                     check_only, cost, 'worker' if remaining <= 0 else 'lock',
                     int((time.monotonic()-entered)*1000))
        raise _AdmissionQueueTimeout('本地配额准入排队超时')
    try:
        if cancelled.is_set():
            raise Deferred('本地配额准入已取消')
        if time.monotonic() >= deadline:
            raise _AdmissionQueueTimeout('本地配额准入已失效')
        with _GUARD:
            pending = _PENDING.get(path)
            if pending is None and _LOCAL_UNTIL.get(path, 0) > _now():
                raise Deferred('共享回报未落库')
        if pending is not None:
            # 另一协程正在把交易所回报写入本地库；在本次准入排队预算内等待
            # 落库完成，避免极小竞态窗口被直接判为“共享回报未落库”。
            # 仅等待，不发送请求、不扣费；超时后仍按原语义拒绝。
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    pending.result(timeout=min(_FLUSH_SECONDS, remaining))
                except Exception:
                    pass
        with _GUARD:
            if _LOCAL_UNTIL.get(path, 0) > _now() or path in _PENDING:
                raise Deferred('共享回报未落库')
        # 等待落库期间调用方可能已取消或排队预算已过期，必须在扣费前复核。
        if cancelled.is_set():
            raise Deferred('本地配额准入已取消')
        if time.monotonic() >= deadline:
            raise _AdmissionQueueTimeout('本地配额准入已失效')
        if check_only:
            _update(path, cost, False, check_only=True)
        else:
            _update(path, cost, priority)
    finally:
        _ADMIT_LOCK.release()


async def _dispatch_admit(path, cost, cancelled, stop):
    # Never replay admission. A worker already inside SQLite may have charged.
    stop = min(stop, _EARLIER.get())
    slots = _SLOTS
    if stop <= time.monotonic() or not slots.acquire(blocking=False):
        raise _AdmissionQueueTimeout("正式归因准入已过期或排队已满")
    try:
        work = _DISPATCH.submit(copy_context().run, _serialized_admit,
                                path, cost, False, False, cancelled, stop)
    except BaseException:
        slots.release()
        raise
    work.add_done_callback(lambda _: slots.release())
    future = asyncio.wrap_future(work)
    # Keep the slot until the worker actually consumes the item, even on timeout.
    future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
    try:
        done, _ = await asyncio.wait([future], timeout=max(0., stop-time.monotonic()))
        if not done or time.monotonic() >= stop:
            _LOG.warning("formal attribution admission timeout cost=%d", cost)
            raise Deferred("正式归因准入超时，扣费状态未确认")
        future.result()
    finally:
        cancelled.set()


async def _admit_once(cost, priority, check_only):
    if ENV not in os.environ:
        return
    if type(cost) is not int or cost <= 0 or type(priority) is not bool:
        raise Deferred('无效请求额度')
    path = Path(os.environ[ENV])
    with _GUARD:
        pending = _PENDING.get(path)
    try:
        if pending:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(pending)), _FLUSH_SECONDS)
        with _GUARD:
            if _LOCAL_UNTIL.get(path,0) > _now() or path in _PENDING:
                raise Deferred('共享回报未落库')
        cancelled = Event()
        native = priority or _NATIVE.get()
        off_dispatch = ((_FACTS.get() and not _ATTRIBUTION.get())
                        or (check_only and _ATTRIBUTION.get()))
        queue_seconds = _OFF_DISPATCH_SECONDS if off_dispatch and not native else _LOCAL_QUEUE_SECONDS
        try:
            stop = time.monotonic() + queue_seconds
            if check_only and not native and _CHECK_UNTIL.get() != math.inf:
                # Preserve account/lane context and serialize with the normal writers.
                stop = min(stop, _CHECK_UNTIL.get())
                await get_running_loop().run_in_executor(
                    _CHECKS, copy_context().run, _serialized_admit,
                    path, cost, native, True, cancelled, stop)
            elif (not check_only and not native and _ATTRIBUTION.get()
                  and os.environ.get('TRADING_PORTFOLIO') == 'four-v1'):
                await _dispatch_admit(path, cost, cancelled, stop)
            else:
                await asyncio.to_thread(_serialized_admit, path, cost, native,
                                        check_only, cancelled, stop)
        except CancelledError:
            cancelled.set()
            raise
    except (ValueError, OSError, sqlite3.Error, OverflowError, asyncio.TimeoutError) as exc:
        raise Deferred('共享出口配额暂不可用') from exc
    with _GUARD:
        if _LOCAL_UNTIL.get(path,0) > _now() or _BUFFER.get(path,(0,0))[1] > _now():
            raise Deferred('共享禁令待确认')


def _report_busy(exc):
    """Only SQLite lock contention is transient. Python <3.11 lacks result codes."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return (code & 255) in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED and extended codes
    return str(exc) in ('database is locked', 'database table is locked', 'database is busy')


def _flush(path):
    while True:
        with _GUARD:
            if path not in _BUFFER:
                del _PENDING[path]
                return
            used, until = _BUFFER.pop(path)
        # Only retry the zero-cost report (max weight and absolute ban expiry).
        # Never replay admission, a debit or an HTTP call. Keep _PENDING visible
        # and release _GUARD while SQLite waits, including for incoming bans.
        started = time.monotonic()
        for attempt in range(1, 5):
            try:
                _update(path, 0, False, used, until)
            except Exception as exc:
                elapsed = time.monotonic() - started
                delay = .01 * attempt
                busy = _report_busy(exc)
                if (busy and attempt < 4
                        and elapsed + delay + _BUSY_SECONDS < _FLUSH_SECONDS):
                    time.sleep(delay)
                    continue
                with _GUARD:
                    _LOCAL_UNTIL[path] = max(_LOCAL_UNTIL.get(path, 0), until, _now()+WINDOW)
                # Do not print exception text, SQL, headers, paths or account data.
                _LOG.warning(
                    '共享出口回报失败，暂停本地非保护读取 error_type=%s sqlite_code=%s '
                    'busy=%s attempts=%d elapsed_ms=%d',
                    type(exc).__name__, getattr(exc, 'sqlite_errorcode', None),
                    busy, attempt, round(elapsed * 1000))
            else:
                if attempt > 1:
                    _LOG.info('共享出口回报锁等待后写入成功 attempts=%d elapsed_ms=%d',
                              attempt, round((time.monotonic() - started) * 1000))
            break


def observe(status, headers, *, limited=False):
    """不传递完整响应、签名或账户数据，异步落盘不能覆盖原始交易结果。"""
    if ENV not in os.environ:
        return
    path = Path(os.environ[ENV])
    try:
        used = int(headers.get('X-MBX-USED-WEIGHT-1M', 0))
    except (ValueError, TypeError, OverflowError):
        used = 0
    until = 0
    if status in (418, 429) or limited:
        try:
            delay = float(headers.get('Retry-After', 0))
        except (ValueError, TypeError, OverflowError):
            delay = 0
        until = _now()+max(WINDOW*(2 if status==418 else 1), delay if math.isfinite(delay) else 0)
    if used <= 0 and not until:
        return
    with _GUARD:
        if until:
            _LOCAL_UNTIL[path] = max(_LOCAL_UNTIL.get(path,0),until)
        prior, old_until = _BUFFER.get(path,(0,0))
        _BUFFER[path] = (max(prior,used),max(old_until,until))
        if path not in _PENDING:
            try:
                _PENDING[path] = _WRITER.submit(_flush, path)
            except RuntimeError:
                _LOCAL_UNTIL[path] = max(_LOCAL_UNTIL.get(path,0), until, _now()+WINDOW)


async def drain():
    with _GUARD:
        pending = list(_PENDING.values())
    await asyncio.gather(*(asyncio.shield(asyncio.wrap_future(f)) for f in pending))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='离线创建同出口读请求预算')
    parser.add_argument('path', type=Path)
    parser.add_argument('--four-gid', type=int, help='离线新建专用目录和三层预算库，共享组 GID')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--reserve', type=int)
    args = parser.parse_args()
    if args.four_gid is not None and args.limit is None and args.reserve is None:
        provision_four(args.path, args.four_gid)
    elif args.four_gid is None and args.limit is not None and args.reserve is not None:
        initialize(args.path, limit=args.limit, reserve=args.reserve)
    else:
        parser.error('choose --four-gid or both --limit and --reserve')


def observe_market_body(status, headers, body):
    """行情端点可能在成功状态或普通客户端错误中返回交易所限流码。"""
    if isinstance(body, str):
        import json
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return False
    if not isinstance(body, dict) or str(body.get('code', '')).strip() != '-1003':
        return False
    if status not in (418, 429):
        observe(status, headers, limited=True)
    return True
