"""Grid-local weighted REST budget with server-directed IP cooldown.

All-account ownership scans remain all-account. This caps this executor, not
other processes on the same IP; server headers provide the shared-IP backstop.
"""
import asyncio
import time
from email.utils import parsedate_to_datetime
from contextvars import ContextVar
from collections import deque
import aiohttp
from shared.binance_api import BinanceClient, BinanceAPIError
from .read_recovery import ExchangeReadUnavailable
from shared.readonly_client import ReadOnlyBinanceClient, ReadOnlyViolationError


_HTTP_STATUS = ContextVar('grid_request_http_status', default=None)


def request_weight(method, endpoint, params=None):
    name = endpoint.rsplit('/', 1)[-1]
    if name in ('openOrders', 'openAlgoOrders') and method.upper() == 'GET':
        return 1 if (params or {}).get('symbol') else 40
    if name in ('income', 'dual'):
        return 30
    if name in ('positionRisk', 'account', 'balance', 'accountConfig', 'symbolConfig',
                'allOrders', 'userTrades', 'algoOrder'):
        return 5
    if name in ('order', 'listenKey', 'exchangeInfo', 'price', 'premiumIndex'):
        return 1
    return 40  # Unknown endpoints must not silently consume unbudgeted weight.


class RequestBudget:
    def __init__(self, limit=1200, *, ip_soft_limit=1800, clock=time.monotonic, sleep=asyncio.sleep):
        self.limit, self.clock, self.sleep = limit, clock, sleep
        self.ip_soft_limit = ip_soft_limit
        self.used = deque()
        self.cooldown_until = 0.0
        self.last_ip_weight = None
        self.last_ip_observed_at = None
        self.guard = asyncio.Lock()

    def has_capacity(self, weight):
        now = self.clock()
        while self.used and self.used[0][0] <= now - 60:
            self.used.popleft()
        return (0 < weight <= self.limit and now >= self.cooldown_until
                and sum(w for _, w in self.used) + weight <= self.limit)

    async def acquire(self, weight):
        if not 0 < weight <= self.limit:
            raise ValueError('invalid request weight')
        while True:
            async with self.guard:
                now = self.clock()
                while self.used and self.used[0][0] <= now - 60:
                    self.used.popleft()
                delay = max(0, self.cooldown_until - now)
                if sum(w for _, w in self.used) + weight > self.limit:
                    delay = max(delay, self.used[0][0] + 60 - now)
                if delay <= 0:
                    self.used.append((now, weight))
                    return
            await self.sleep(delay)

    def observe(self, status, headers):
        headers = {k.lower(): v for k, v in headers.items()}
        now = self.clock()
        if status in (429, 418):
            try:
                retry = float(headers.get('retry-after', 0))
            except (ValueError, TypeError):
                retry = 0
            self.cooldown_until = max(self.cooldown_until, now + max(retry, 120 if status == 418 else 60))
        try:
            used = int(headers.get('x-mbx-used-weight-1m', 0))
        except (ValueError, TypeError):
            used = 0
        if 'x-mbx-used-weight-1m' in headers:
            self.last_ip_weight, self.last_ip_observed_at = used, now
        if used >= self.ip_soft_limit:
            # Leave headroom for other services and execution cleanup.
            delay = 60
            if getattr(self, 'align_soft_cooldown_to_server_minute', False):
                try:
                    server_date = parsedate_to_datetime(headers.get('date', ''))
                    if server_date.tzinfo is not None:
                        # This opt-in only controls successful-response soft
                        # headroom. Existing hard 429/418 backoff is never cut.
                        delay = 61 - server_date.second
                except (ValueError, TypeError, IndexError, OverflowError):
                    pass
            self.cooldown_until = max(self.cooldown_until, now + delay)


class GridBinanceClient(BinanceClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_budget = RequestBudget()
        # Soft IP headroom is checked again just after the server minute rolls.
        # True 429/418 Retry-After remains a lower bound in observe().
        self.request_budget.align_soft_cooldown_to_server_minute = True
        self._recent_requests = deque(maxlen=2048)

    def request_metrics(self):
        budget = self.request_budget
        now = budget.clock()
        while budget.used and budget.used[0][0] <= now-60:
            budget.used.popleft()
        while self._recent_requests and self._recent_requests[0][0] <= now-60:
            self._recent_requests.popleft()
        weights = {}
        for _,endpoint,weight in self._recent_requests:
            weights[endpoint] = weights.get(endpoint,0)+weight
        return dict(local_weight=sum(w for _,w in budget.used),local_limit=budget.limit,
                    cooldown_ms=max(0,int((budget.cooldown_until-now)*1000)),
                    last_ip_weight=budget.last_ip_weight,
                    last_ip_age_ms=(int((now-budget.last_ip_observed_at)*1000)
                                    if budget.last_ip_observed_at is not None else None),
                    weight_by_endpoint=weights)

    async def _init_session(self):
        if self.session is None or self.session.closed:
            trace = aiohttp.TraceConfig()
            async def observed(session, context, params):
                _HTTP_STATUS.set(params.response.status)
                self.request_budget.observe(params.response.status, params.response.headers)
            trace.on_request_end.append(observed)
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                headers={'X-MBX-APIKEY': self._api_key, 'Content-Type': 'application/json'},
                trace_configs=[trace])

    async def _request_once(self, method, endpoint, params=None, signed=True):
        reading = method.upper() == 'GET' and not getattr(self, 'observer_read_only', False)
        if reading and not self.request_budget.has_capacity(request_weight(method, endpoint, params)):
            cause = ('ip_cooldown' if self.request_budget.clock()<self.request_budget.cooldown_until
                     else 'local_weight')
            raise ExchangeReadUnavailable('request_budget_'+cause, endpoint=endpoint)
        await self.request_budget.acquire(request_weight(method, endpoint, params))
        self._recent_requests.append((self.request_budget.clock(), endpoint.split('?',1)[0],
                                      request_weight(method,endpoint,params)))
        status_token = _HTTP_STATUS.set(None)
        try:
            return await super()._request_once(method, endpoint, params, signed)
        except Exception as exc:
            code = exc.code if isinstance(exc, BinanceAPIError) else None
            if code == -1003:
                self.request_budget.observe(429, {})
            status = getattr(exc, 'status_code', None) or getattr(exc, 'status', None) or _HTTP_STATUS.get()
            transient = (code in (-1003, -1001, -1007)
                         or status in (418, 429, 500, 502, 503, 504)
                         or isinstance(exc, (asyncio.TimeoutError, aiohttp.ClientConnectionError)))
            if reading and transient:
                raise ExchangeReadUnavailable(type(exc).__name__, api_code=code, endpoint=endpoint) from None
            raise
        finally:
            _HTTP_STATUS.reset(status_token)


class GridObserverDeferred(RuntimeError):
    """The observer must leave request weight available for execution."""

    status_code = 429  # Do not enter BinanceClient's immediate retry loop.


class GridObserverClient(ReadOnlyBinanceClient, GridBinanceClient):
    observer_read_only = True
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_budget.ip_soft_limit = 1500
        self.request_budget.align_soft_cooldown_to_server_minute = False
        self._clock_offset_ms = 0

    def _generate_signature(self, params):
        params["timestamp"] += self._clock_offset_ms
        return super()._generate_signature(params)

    async def _observer_get(self, method, endpoint, params, signed):
        if not self.request_budget.has_capacity(request_weight(method, endpoint, params)):
            raise GridObserverDeferred("grid observer request budget exhausted")
        try:
            return await super()._request_once(method, endpoint, params, signed)
        except BinanceAPIError as exc:
            if exc.code == -1003:
                raise GridObserverDeferred("Binance IP request quota exhausted") from exc
            raise

    async def _request_once(self, method, endpoint, params=None, signed=True):
        if method.upper() != "GET":
            raise ReadOnlyViolationError(method, endpoint, instance_id=self.instance_id)
        try:
            return await self._observer_get(method, endpoint, params, signed)
        except BinanceAPIError as exc:
            if exc.code != -1021 or not signed:
                raise

        before = int(time.time() * 1000)
        clock = await self._observer_get("GET", "/fapi/v1/time", None, False)
        after = int(time.time() * 1000)
        server_time = clock.get("serverTime") if isinstance(clock, dict) else None
        if type(server_time) is not int or server_time <= 0 or not 0 <= after - before <= 2000:
            raise GridObserverDeferred("Binance clock sample unavailable")
        self._clock_offset_ms = server_time - (before + after) // 2
        try:
            return await self._observer_get(method, endpoint, params, signed)
        except BinanceAPIError as exc:
            if exc.code == -1021:
                raise GridObserverDeferred("Binance timestamp rejected after resync") from exc
            raise
