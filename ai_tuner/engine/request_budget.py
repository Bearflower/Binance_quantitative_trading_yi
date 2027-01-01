"""AI-only request admission; no financial-data cache and no automatic replay.

All clients in this event loop share per-host pacing and observed IP headroom.
AI_GET_BUDGET_DB optionally adds a shared host clock for participating reads.
This does not bound other clients or rate-limit write operations.
Admission happens before the base client signs a request. Genuine exchange
errors still propagate, and evidence freshness/coverage rules remain unchanged.
"""
from __future__ import annotations

import asyncio
try:
    from asyncio import timeout as queue_timeout
except ImportError:  # Python 3.10
    from async_timeout import timeout as queue_timeout
import math
import os
from pathlib import Path
import sqlite3
from threading import Lock
import time
import weakref
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit, urlencode
from yarl import URL

import aiohttp
import structlog

from ai_tuner.engine import process_budget
from ai_tuner.monitor.observation_clock import TIME_URL
from shared import binance_api, egress_budget
from shared.binance_api import BinanceAPIError, BinanceClient
from shared.readonly_client import ReadOnlyBinanceClient


class BudgetYieldError(BinanceAPIError):
    """本地预算让路异常：请求等待超时，选择保留数据缺口、等待下次采样重试。

    这是 AI 采样侧主动放弃，不属于交易所真实故障；
    重试装饰器应识别其 ``retryable = False`` 属性，不重试、不记 error。
    真实交易所返回的 -1003 仍按既有语义重试（本异常不会沿那条路径抛出）。
    """

    retryable = False


logger = structlog.get_logger(__name__)
# Operational headroom, not an investment/risk acceptance threshold. The incident
# reported a 2400/min IP limit. Pause AI at 1800, leaving room for trading clients.
SOFT_IP_WEIGHT = 1800
# Two income reads plus account, identity and clock reads. This is a local
# early yield only, never an entitlement to exchange capacity.
AUXILIARY_HEADROOM = 100
MAX_WAIT_SECONDS = 75.0
_BUDGETS = weakref.WeakKeyDictionary()
NATIVE_PRIORITY = -10
ATTRIBUTION_PRIORITY = -5
OBSERVATION_PRIORITY = 0
DEFAULT_PRIORITY = 10
BACKGROUND_PRIORITY = 20
_REQUEST_PRIORITY = ContextVar('ai_request_priority', default=DEFAULT_PRIORITY)
_REQUEST_DEADLINE = ContextVar('ai_request_deadline', default=None)
_GET_TRANSPORT_SCOPE = ContextVar('ai_get_transport_scope', default=None)


@contextmanager
def request_priority(priority=DEFAULT_PRIORITY, *, deadline=None):
    """Opt-in task-local priority and absolute monotonic deadline.

    Does not preempt an HTTP request or bypass exchange cooldown/headroom.
    Child tasks inherit the scope; nested scopes cannot extend a deadline.
    """
    previous = _REQUEST_DEADLINE.get()
    if previous is not None:
        deadline = previous if deadline is None else min(previous, deadline)
    priority_token = _REQUEST_PRIORITY.set(priority)
    deadline_token = _REQUEST_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _REQUEST_DEADLINE.reset(deadline_token)
        _REQUEST_PRIORITY.reset(priority_token)


def _remaining_timeout():
    deadline = _REQUEST_DEADLINE.get()
    return MAX_WAIT_SECONDS if deadline is None else max(
        0.0, min(MAX_WAIT_SECONDS, deadline - time.monotonic()))


@contextmanager
def attribution_priority(account, *, deadline):
    from shared.live_portfolio import four_live
    if account == 'default' and egress_budget.ENV in os.environ and four_live():
        from shared.attribution_slot import attribution_slot
        from contextlib import ExitStack
        with ExitStack() as stack:
            try:
                stack.enter_context(attribution_slot(Path(os.environ[egress_budget.ENV]).with_name('attribution.slot')))
            except (OSError, RuntimeError, ValueError) as exc:
                raise egress_budget.Deferred("custody attribution slot unavailable") from exc
            stack.enter_context(egress_budget.main_attribution(deadline=deadline))
            stack.enter_context(request_priority(ATTRIBUTION_PRIORITY, deadline=deadline))
            yield
    else:
        with request_priority(BACKGROUND_PRIORITY, deadline=deadline):
            yield


def global_cooldown_remaining():
    # Current base waits inside _request_once, after dispatch. Check the same
    # guard before taking the HTTP lock, without ever clearing or shortening it.
    guard = getattr(binance_api, '_global_cooldown', None)
    read = getattr(guard, '_remaining_seconds', None)
    return max(0.0, read()) if callable(read) else 0.0


def legacy_cooldown_remaining(url):
    """Honor the deployed transport guard too, when present in the base image."""
    guard = getattr(binance_api, 'binance_cooldown', None)
    return max(global_cooldown_remaining(), guard.remaining(url) if guard is not None else 0.0)


_STORE_ERRORS = (OSError, sqlite3.Error, ValueError, OverflowError)
# A failed response-side publication must not replace the exchange error or
# unblock reads to a different host from this process.
_UNPUBLISHED = {}
_PENDING_LOCK = Lock()


def _check_published(path):
    with _PENDING_LOCK:
        if _UNPUBLISHED.get(path, 0) > time.monotonic():
            raise BudgetYieldError(-1003, '共享冷却未落库，暂停采样')


async def _reserve_shared(path):
    _check_published(path)
    try:
        wait = await asyncio.to_thread(process_budget.reserve, path)
        _check_published(path)
        return wait
    except _STORE_ERRORS as exc:
        raise BudgetYieldError(-1003, '共享采样预算不可用') from exc


_PUBLICATIONS = set()


def _publish_shared(budget):
    """Queue cooldown persistence without waiting on I/O in HTTP cleanup."""
    path = budget.shared_path
    if path is None:
        return
    now = time.monotonic()
    until = max(budget.blocked_until, now + global_cooldown_remaining())
    if until <= max(now, budget.reported_until):
        return
    budget.reported_until = until
    with _PENDING_LOCK:
        _UNPUBLISHED[path] = max(_UNPUBLISHED.get(path, 0), until)

    def finished(future):
        with _PENDING_LOCK:
            _PUBLICATIONS.discard(future)
            if not future.cancelled() and future.exception() is None:
                if _UNPUBLISHED.get(path, 0) <= until:
                    _UNPUBLISHED.pop(path, None)
                return
        logger.warning('共享采样冷却写入失败，本进程保留冷却')

    try:
        future = asyncio.get_running_loop().run_in_executor(None, process_budget.extend, path, until)
    except RuntimeError:
        logger.warning('共享采样冷却未提交，本进程保留冷却')
        return
    with _PENDING_LOCK:
        _PUBLICATIONS.add(future)
    future.add_done_callback(finished)


class RequestBudget:
    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.lock = asyncio.Lock()
        self.shared_path = (Path(os.environ['AI_GET_BUDGET_DB']) if 'AI_GET_BUDGET_DB' in os.environ
                            and egress_budget.ENV not in os.environ else None)
        self.clock, self.sleep = clock, sleep
        self.auxiliary_until = 0.0
        self.reported_until = 0.0
        self.blocked_until = 0.0
        self.next_request = 0.0
        self._waiters = []
        self._sequence = 0
        self._changed = asyncio.Event()

    def observe(self, status, headers):
        now = self.clock()
        delay = 0.0
        if status in (418, 429):
            delay = 120.0 if status == 418 else 60.0
            try:
                retry = float(headers.get('Retry-After', ''))
                if math.isfinite(retry) and retry > 0:
                    delay = max(delay, retry)
            except (TypeError, ValueError):
                pass
        try:
            weight = int(headers.get('X-MBX-USED-WEIGHT-1M', ''))
            if weight >= SOFT_IP_WEIGHT - AUXILIARY_HEADROOM:
                self.auxiliary_until = max(self.auxiliary_until, now + 61)
            if weight >= SOFT_IP_WEIGHT:
                # A full minute from observation avoids reliance on client/server
                # clock agreement or a stale Date header. Never clear a longer ban.
                delay = max(delay, 60.0)
        except (TypeError, ValueError):
            pass
        if delay:
            self.blocked_until = max(self.blocked_until, now + delay + 1.0)

    def _delay(self, url):
        now = self.clock()
        cooldown = legacy_cooldown_remaining(url) if url else 0.0
        return max(self.blocked_until - now, self.next_request - now,
                   cooldown + 1.0 if cooldown > 0 else 0.0)

    async def admit(self, url=''):
        # Kept for callers using admission directly (without HTTP serialization).
        deadline = self.clock() + MAX_WAIT_SECONDS
        while True:
            wait = self._delay(url)
            if wait <= 0:
                self.next_request = self.clock() + .25
                return
            self._check_deadline(deadline, wait)
            await self.sleep(wait)

    def _check_deadline(self, deadline, wait=0):
        if self.clock() + wait >= deadline:
            raise BudgetYieldError(-1003, 'AI 请求预算等待超时；保留数据缺口，下次采样重试')

    async def _queue_wait(self, operation, deadline):
        # A stalled owner might never signal the next queued request.
        self._check_deadline(deadline)
        async with queue_timeout(max(0, deadline - self.clock())):
            await operation()

    @asynccontextmanager
    async def _dispatch(self, deadline):
        await self._queue_wait(self.lock.acquire, deadline)
        try:
            yield
        finally:
            self.lock.release()

    def _check_auxiliary(self, priority):
        if priority in (ATTRIBUTION_PRIORITY, OBSERVATION_PRIORITY, BACKGROUND_PRIORITY) and self.clock() < self.auxiliary_until:
            from shared.live_portfolio import four_live
            if four_live():
                raise BudgetYieldError(-1003, '辅助读取让出主账户采样余量')

    @asynccontextmanager
    async def slot(self, url):
        """Priority/FIFO queue; hold the dispatch lock only during HTTP.

        All queue mutations are synchronous on the owning event loop. Cancellation
        removes the entry and wakes successors even if it occurs during cooldown.
        """
        deadline = self.clock() + MAX_WAIT_SECONDS
        scoped_deadline = _REQUEST_DEADLINE.get()
        if scoped_deadline is not None:
            deadline = min(deadline, scoped_deadline)
        self._sequence += 1
        entry = (_REQUEST_PRIORITY.get(), self._sequence)
        self._waiters.append(entry)
        logged = False
        try:
            while True:
                self._check_deadline(deadline)
                self._check_auxiliary(entry[0])
                if entry != min(self._waiters):
                    # A sleeping head cannot signal us until after cooldown.
                    # Reject only if even immediate promotion would be too late.
                    if scoped_deadline is not None:
                        self._check_deadline(deadline, self._delay(url))
                    await self._queue_wait(self._changed.wait, deadline)
                    continue
                wait = self._delay(url)
                if wait > 0:
                    self._check_deadline(deadline, wait)
                    if wait >= 1 and not logged:
                        logger.info('AI 采样请求等待 IP 预算恢复', host=urlsplit(url).netloc,
                                    wait_seconds=round(wait, 2))
                        logged = True
                    await self.sleep(wait)
                    continue
                async with self._dispatch(deadline):
                    # Another priority or response/cooldown may have arrived
                    # while the previous HTTP request owned the lock.
                    self._check_deadline(deadline)
                    if entry != min(self._waiters) or self._delay(url) > 0:
                        continue
                    if self.shared_path is not None:
                        wait = await _reserve_shared(self.shared_path)
                        self._check_deadline(deadline, wait)
                        if wait > 0:
                            self.next_request = max(self.next_request, self.clock() + wait)
                            continue
                        # A cancelled or preempted read can waste a slot, never
                        # dispatch a request in the background after cancellation.
                        if entry != min(self._waiters) or self._delay(url) > 0:
                            continue
                    self.next_request = self.clock() + .25
                    self._check_auxiliary(entry[0])
                    yield
                    return
        finally:
            self._waiters.remove(entry)
            self._changed.set()
            self._changed = asyncio.Event()


# Optional short-lived read telemetry. Do not log URLs, parameters or identifiers.
try:
    _REST_AUDIT_END = int(os.getenv("REST_GET_AUDIT_UNTIL", "0"))
except ValueError:
    _REST_AUDIT_END = 0


class _BudgetedRequests:
    _trade_lookup_exempt = False

    def _egress_lane(self, name):
        if name in ('order', 'algoOrder') and not isinstance(self, ReadOnlyBinanceClient):
            return 'protection'
        return 'background'

    async def _admit_egress(self, endpoint, params):
        try:
            await super()._admit_egress(endpoint, params)
        except egress_budget.Deferred as exc:
            # Only report known route names. Never log URLs, query strings or identifiers.
            route = endpoint.rsplit('/', 1)[-1] if isinstance(endpoint, str) else ''
            if route not in {'allAlgoOrders', 'positionRisk', 'userTrades', 'income',
                             'account', 'accountConfig', 'openOrders', 'openAlgoOrders',
                             'order', 'algoOrder', 'balance', 'dual', 'time'}:
                route = 'other'
            raise BudgetYieldError(-1003, f'跨服务配额让路，保留缺口 route={route} reason={type(exc).__name__}') from exc

    async def _request(self, method, endpoint, params=None, signed=True, **kwargs):
        operation = super()._request(method, endpoint, params, signed, **kwargs)
        if method.upper() != 'GET':
            return await operation
        # Bound the PUBLIC call too: inherited transient-error retries must not
        # obtain a fresh 75s budget on every transport attempt.
        return await asyncio.wait_for(operation, timeout=_remaining_timeout())

    def request_budget(self, url):
        loop = asyncio.get_running_loop()
        budgets = _BUDGETS.setdefault(loop, {})
        return budgets.setdefault(urlsplit(url).netloc, RequestBudget())

    def _request_url(self, endpoint, signed):
        # Match BinanceClient public PM fallback; keys must describe the actual
        # HTTP host, not an API credential or merely the configured base host.
        base = self.base_url
        if (not signed and self.use_unified_account
                and not endpoint.startswith('/papi/')
                and self._get_endpoint(endpoint) == endpoint):
            base = 'https://fapi.binance.com'
        return base + endpoint

    async def _init_session(self):
        if self.session is None or self.session.closed:
            trace = aiohttp.TraceConfig()
            trace.on_request_start.append(self._request_started)
            trace.on_request_end.append(self._observe_response)
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), trace_configs=[trace],
                request_class=self._read_request_class(),
                headers={'X-MBX-APIKEY': self._api_key,
                         'Content-Type': 'application/json'})

    def _read_request_class(self):
        client = self

        class FreshReadRequest(aiohttp.ClientRequest):
            async def send(self, connection):
                # Only GET reads change. Write authorization/ambiguity behavior is untouched.
                scope = _GET_TRANSPORT_SCOPE.get()
                if self.method == 'GET' and (scope is None or self.url.origin() != scope[0]):
                    raise ValueError('GET transport origin changed')
                if self.method == 'GET' and scope[1]:
                    pairs = list(self.url.query.items())
                    params = dict(pairs)
                    if len(params) != len(pairs) or 'timestamp' not in params or 'signature' not in params:
                        raise ValueError('signed GET origin or parameters invalid')
                    params.pop('signature')
                    params['timestamp'] = int(time.time()*1000)
                    params['signature'] = client._generate_signature(params)
                    # Match the exact HMAC-encoded bytes, including valid order IDs with / or :.
                    self.url = URL(str(self.url.with_query(None))+'?'+urlencode(params), encoded=True)
                    self.original_url = self.url
                return await super().send(connection)

        return FreshReadRequest

    async def _request_started(self, session, context, params):
        context.started_monotonic = time.monotonic()

    async def _observe_response(self, session, context, params):
        budget = self.request_budget(str(params.url))
        budget.observe(params.response.status, params.response.headers)
        if params.method == 'GET':
            _publish_shared(budget)
            if time.time() < _REST_AUDIT_END:
                leaf = params.url.path.rsplit('/', 1)[-1]
                if leaf not in {'allAlgoOrders', 'userTrades', 'income', 'account', 'positionRisk',
                                'accountConfig', 'order', 'algoOrder', 'time', 'openOrders', 'openAlgoOrders'}:
                    leaf = 'other'
                logger.info('rest_get_observed', route=leaf, http_status=params.response.status)
        scope = _GET_TRANSPORT_SCOPE.get()
        if (scope and scope[2] is not None and params.method == 'GET'
                and params.response.status == 200 and not params.response.history
                and str(params.response.url) == TIME_URL):
            scope[2].append(True)
        if params.method != 'GET' or params.response.status != 400:
            return
        try:
            data = await params.response.json()
        except (aiohttp.ClientError, ValueError, TypeError):
            return
        if isinstance(data, dict) and str(data.get('code')) == '-1021':
            # Never log URL query, keys, signatures, order IDs or raw response messages.
            url = params.response.url
            stamp = url.query.get('timestamp', '')
            age = int(time.time()*1000)-int(stamp) if stamp.isdecimal() else None
            started = getattr(context, 'started_monotonic', None)
            logger.info('签名GET时间窗拒绝诊断', host=url.host, endpoint=url.path,
                        signed_age_ms=age,
                        request_elapsed_ms=round((time.monotonic()-started)*1000) if started is not None else None)

    async def _request_once(self, method, endpoint, params=None, signed=True):
        if method.upper() != 'GET':
            # Preserve write idempotency, ambiguity checks and timing unchanged.
            return await super()._request_once(method, endpoint, params, signed)
        url = self._request_url(endpoint, signed)
        budget = self.request_budget(url)
        # Includes queueing, pacing, cooldown and HTTP. Never wait indefinitely
        # behind another sampler, and never reuse an already-signed timestamp.
        return await asyncio.wait_for(
            self._admitted_read(budget, url, method, endpoint, params, signed),
            timeout=_remaining_timeout())

    async def _admitted_read(self, budget, url, method, endpoint, params, signed):
        async with budget.slot(url):
            # Preserve the original dispatch scope across redirects, even if Location
            # strips every query parameter; the key must never follow another origin.
            # Observe only an existing public read. Trace confirms the final URL
            # and absence of redirects. No additional request or response read.
            probe = (isinstance(self, ReadOnlyBinanceClient) and not self.testnet
                     and not self.use_unified_account and method == 'GET'
                     and signed is False and not params and url == TIME_URL)
            direct = [] if probe else None
            token = _GET_TRANSPORT_SCOPE.set((URL(url).origin(), bool(signed), direct))
            try:
                if probe:
                    sent, mono = time.time_ns()//1_000_000, time.monotonic_ns()//1_000_000
                data = await super()._request_once(method, endpoint, params, signed)
                if direct == [True] and isinstance(data, dict):
                    received, end = time.time_ns()//1_000_000, time.monotonic_ns()//1_000_000
                    stamp = data.get('serverTime')
                    if type(stamp) is int and stamp > 0:
                        self._classic_clock_probe = (sent, received, mono, end, stamp)
                return data
            finally:
                _GET_TRANSPORT_SCOPE.reset(token)
                # Body-level -1003 may have extended the original header cooldown.
                _publish_shared(budget)


class BudgetedBinanceClient(_BudgetedRequests, BinanceClient):
    """AI runtime client; existing write safety boundaries remain in base."""


class BudgetedReadOnlyBinanceClient(_BudgetedRequests, ReadOnlyBinanceClient):
    """Evidence client retaining the original fail-closed write prohibition."""
