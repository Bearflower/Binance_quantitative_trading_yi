"""Grid-local weighted REST budget with server-directed IP cooldown.

All-account ownership scans remain all-account. This caps this executor, not
other processes on the same IP; server headers provide the shared-IP backstop.
"""
import asyncio
from copy import deepcopy
import logging
import time
from email.utils import parsedate_to_datetime
from contextvars import ContextVar
from collections import deque
import aiohttp
from urllib.parse import urlencode
from yarl import URL
from shared.binance_api import BinanceClient, BinanceAPIError
from shared import egress_budget
from .read_recovery import ExchangeReadUnavailable, QuotaDeferred
from contextlib import contextmanager
from shared.api_retry_config import get_api_retry
from shared.utils import retry_on_failure
from shared.binance_api import _NON_RETRYABLE_ERROR_CODES
from shared.readonly_client import ReadOnlyBinanceClient, ReadOnlyViolationError


_GRID_GET = ContextVar('grid_get_transport', default=None)


class _GridRequest(aiohttp.ClientRequest):
    async def send(self, connection):
        # TCP setup and socket queueing can consume the whole signature window.
        # Re-sign only an admitted GET, never retry or modify an order submission.
        if self.method == 'GET':
            scope = _GRID_GET.get()
            if scope is None or self.url.origin() != scope[0]:
                raise ValueError('grid GET origin changed')
            if scope[1]:
                pairs = list(self.url.query.items())
                params = dict(pairs)
                if len(params) != len(pairs) or not {'timestamp', 'signature'} <= params.keys():
                    raise ValueError('invalid signed grid GET')
                scope[3]['sent'] = time.monotonic()
                params.pop('signature')
                params['timestamp'] = int(time.time()*1000)
                params['signature'] = scope[2](params)
                self.url = URL(str(self.url.with_query(None))+'?'+urlencode(params), encoded=True)
                self.original_url = self.url
        return await super().send(connection)


_HTTP_STATUS = ContextVar('grid_request_http_status', default=None)
_IP_TICKET = ContextVar('grid_request_ip_ticket', default=None)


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


_PRIORITY = ContextVar('grid_request_priority', default='normal')


@contextmanager
def request_priority(priority):
    if priority not in ('normal','safety','protection','committed'):
        raise ValueError('unknown grid request priority')
    token = _PRIORITY.set(priority)
    try:
        yield
    finally:
        _PRIORITY.reset(token)


class RequestBudget:
    def __init__(self, limit=1200, *, ip_soft_limit=1800, clock=time.monotonic, sleep=asyncio.sleep):
        self.limit, self.clock, self.sleep = limit, clock, sleep
        self.ip_soft_limit = ip_soft_limit
        self.hard_ip_limit = 2400
        self.used = deque()
        self.soft_cooldown_until = self.hard_cooldown_until = 0.0
        self.last_ip_weight = self.last_ip_observed_at = None
        self.ip_reset_at = None
        self.last_http_status = None
        self.guard = asyncio.Lock()
        self.ip_pending = {}
        self.server_minute = None
        self._server_second = None

    @property
    def cooldown_until(self):
        return max(self.soft_cooldown_until,self.hard_cooldown_until)

    @cooldown_until.setter
    def cooldown_until(self, value):
        # Backward-compatible manual backoff is always treated as hard.
        self.hard_cooldown_until = value

    def local_ceiling(self, priority):
        reserve = {'normal':200,'safety':100,'committed':100,'protection':0,None:0}[priority]
        return max(1,self.limit-reserve)

    def _prune(self):
        now = self.clock()
        while self.used and self.used[0][0] <= now-60:
            self.used.popleft()
        for key,row in list(self.ip_pending.items()):
            if now-row['issued']>=60:del self.ip_pending[key]
        return now

    def ip_usage(self):
        self._prune()
        baseline=(self.last_ip_weight or 0)
        if self.ip_reset_at is not None and self.clock()>=self.ip_reset_at:baseline=0
        return baseline+sum(row['weight'] for row in self.ip_pending.values())

    def complete(self,ticket):
        row=self.ip_pending.get(id(ticket))
        if row is not None:row['completed']=self.clock()

    def has_capacity(self, weight, *, priority=None):
        now = self._prune()
        critical = priority in ('safety','protection','committed')
        cooldown = self.hard_cooldown_until if critical else self.cooldown_until
        ceiling = self.local_ceiling(priority)
        if not (0<weight<=ceiling and now>=cooldown and sum(w for _,w in self.used)+weight<=ceiling):
            return False
        if priority is not None:
            ip_ceiling = self.hard_ip_limit if critical else self.ip_soft_limit
            return self.ip_usage()+weight<=ip_ceiling
        return True

    def diagnostics(self, weight, priority):
        now = self._prune()
        critical = priority in ('safety','protection','committed')
        return dict(required_weight=weight, priority=priority, local_weight=sum(w for _,w in self.used),
                    local_ceiling=self.local_ceiling(priority), ip_estimated_weight=self.ip_usage(),
                    ip_ceiling=self.hard_ip_limit if critical else self.ip_soft_limit,
                    ip_observation_age_ms=None if self.last_ip_observed_at is None else int((now-self.last_ip_observed_at)*1000),
                    hard_cooldown_ms=max(0,int((self.hard_cooldown_until-now)*1000)),
                    soft_cooldown_ms=max(0,int((self.soft_cooldown_until-now)*1000)))

    def can_plan(self, required):
        # Required already includes the first audit and protection reserve.
        return self.has_capacity(required) and self.ip_usage()+required<=self.ip_soft_limit

    async def acquire(self, weight, *, priority=None, wait=True, track_ip=False):
        if not 0<weight<=self.local_ceiling(priority):
            raise ValueError('invalid request weight')
        while True:
            async with self.guard:
                now = self._prune()
                if self.has_capacity(weight,priority=priority):
                    ticket=(now,weight);self.used.append(ticket)
                    if track_ip:self.ip_pending[id(ticket)]=dict(ticket=ticket,weight=weight,issued=now,completed=None)
                    return ticket
                if not wait:
                    exc=QuotaDeferred('request_headroom')
                    exc.budget_details=self.diagnostics(weight,priority)
                    raise exc
                critical=priority in ('safety','protection','committed')
                cooldown=self.hard_cooldown_until if critical else self.cooldown_until
                delay=max(0,cooldown-now)
                if self.used and sum(w for _,w in self.used)+weight>self.local_ceiling(priority):
                    delay=max(delay,self.used[0][0]+60-now)
                if self.ip_reset_at and self.ip_usage()+weight>(self.hard_ip_limit if critical else self.ip_soft_limit):
                    delay=max(delay,self.ip_reset_at-now)
            await self.sleep(max(.01,delay))

    def release_unsent(self, ticket):
        self.ip_pending.pop(id(ticket),None)
        for index,item in enumerate(self.used):
            if item is ticket:
                del self.used[index]
                return

    def observe(self, status, headers, *, ticket=None):
        headers={k.lower():v for k,v in headers.items()};now=self.clock()
        self.last_http_status=status
        if status in (429,418):
            try: retry=float(headers.get('retry-after',0))
            except (ValueError,TypeError): retry=0
            self.hard_cooldown_until=max(self.hard_cooldown_until,now+max(retry,120 if status==418 else 60))
        used=None
        try:
            candidate=int(headers['x-mbx-used-weight-1m'])
            if candidate>=0:used=candidate
        except (KeyError,ValueError,TypeError):pass
        if used is None:return  # A bad/missing observation cannot erase the last one.
        delay=60
        minute=None
        try:
            server_date=parsedate_to_datetime(headers.get('date',''))
            if server_date.tzinfo is not None:
                delay=61-server_date.second
                minute=int(server_date.timestamp())//60
        except (ValueError,TypeError,IndexError,OverflowError):pass
        if minute is not None and self.server_minute is not None and minute<self.server_minute:
            return  # A late response cannot rewind the authoritative window.
        if minute is not None:
            second = server_date.second
            if (minute == self.server_minute and self._server_second is not None
                    and second < self._server_second):
                # The newer server clock owns the reset deadline. Never settle
                # other outstanding requests using an older response.
                if used > (self.last_ip_weight or 0):
                    self.last_ip_weight = used
                    if used >= self.ip_soft_limit:
                        until = self.ip_reset_at if getattr(self, 'align_soft_cooldown_to_server_minute', False) else now + 60
                        self.soft_cooldown_until = max(self.soft_cooldown_until, until)
                return
            self._server_second = second
        issued=self.ip_pending.get(id(ticket),{}).get('issued',now)
        if ticket is not None:self.ip_pending.pop(id(ticket),None)
        for key,row in list(self.ip_pending.items()):
            if row['completed'] is not None and row['completed']<=issued:
                del self.ip_pending[key]
        same_window=(minute==self.server_minute if minute is not None else
                     self.ip_reset_at is not None and now<self.ip_reset_at)
        self.last_ip_weight=max(self.last_ip_weight or 0,used) if same_window else used
        self.last_ip_observed_at=now
        if minute is not None:self.server_minute=minute
        self.ip_reset_at=now+delay
        if self.last_ip_weight>=self.ip_soft_limit:
            soft_delay=delay if getattr(self,'align_soft_cooldown_to_server_minute',False) else 60
            self.soft_cooldown_until=max(self.soft_cooldown_until,now+soft_delay)


class GridBinanceClient(BinanceClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_budget = RequestBudget()
        self.request_budget.align_soft_cooldown_to_server_minute = True
        self._recent_requests = deque(maxlen=2048)
        self._new_risk_submit_guard = self._transport_budget_guard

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
                    soft_cooldown_ms=max(0,int((budget.soft_cooldown_until-now)*1000)),
                    hard_cooldown_ms=max(0,int((budget.hard_cooldown_until-now)*1000)),
                    last_http_status=budget.last_http_status,hard_ip_limit=budget.hard_ip_limit,
                    last_ip_weight=budget.last_ip_weight,
                    last_ip_age_ms=(int((now-budget.last_ip_observed_at)*1000)
                                    if budget.last_ip_observed_at is not None else None),
                    weight_by_endpoint=weights)

    async def _init_session(self):
        if self.session is None or self.session.closed:
            trace = aiohttp.TraceConfig()
            async def observed(session, context, params):
                _HTTP_STATUS.set(params.response.status)
                self.request_budget.observe(params.response.status, params.response.headers,ticket=_IP_TICKET.get())
            async def reject_read_redirect(session, context, params):
                if params.method == 'GET':
                    raise ValueError('grid GET redirect rejected')
            trace.on_request_redirect.append(reject_read_redirect)
            trace.on_request_end.append(observed)
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                headers={'X-MBX-APIKEY': self._api_key, 'Content-Type': 'application/json'},
                trace_configs=[trace], request_class=_GridRequest)

    def _transport_budget_guard(self, method, endpoint, params):
        priority=None if getattr(self,'observer_read_only',False) else _PRIORITY.get()
        if priority is None:return
        if method.upper()=='DELETE' or (method.upper()=='POST' and (
                str(params.get('closePosition',False)).lower()=='true' or
                str(params.get('reduceOnly',False)).lower()=='true')):
            priority='protection'
        b=self.request_budget;now=b._prune()
        critical=priority in ('safety','protection','committed')
        cooldown=b.hard_cooldown_until if critical else b.cooldown_until
        ip_limit=b.hard_ip_limit if critical else b.ip_soft_limit
        if (now<cooldown or sum(w for _,w in b.used)>b.local_ceiling(priority)
                or b.ip_usage()>ip_limit):
            exc=QuotaDeferred('pre_transport_headroom',endpoint=endpoint,method=method)
            exc.hard_backoff=now<b.hard_cooldown_until
            exc.budget_details=b.diagnostics(request_weight(method,endpoint,params),priority)
            raise exc

    async def _request_read(self, method, endpoint, params, signed):
        class DeferredResult:
            def __init__(self,error):self.error=error
        attempted_write=False
        async def attempt(*args):
            nonlocal attempted_write
            try:return await self._request_once(*args)
            except (ExchangeReadUnavailable,GridObserverDeferred) as exc:
                if isinstance(exc,QuotaDeferred) and method.upper()!='GET' and attempted_write:
                    exc.before_transport=False
                    exc.uncertain_write=True
                return DeferredResult(exc)
            except Exception:
                if method.upper()!='GET':attempted_write=True
                raise
        cfg=get_api_retry()['read']
        result=await retry_on_failure(max_retries=int(cfg['max_retries']),delay=float(cfg['delay_seconds']),
            backoff=float(cfg['backoff']),non_retryable_codes=_NON_RETRYABLE_ERROR_CODES)(attempt)(method,endpoint,params,signed)
        if isinstance(result,DeferredResult):raise result.error
        return result

    def _egress_lane(self, name):
        if _PRIORITY.get() in ('safety','committed','protection'):
            return 'protection'
        return super()._egress_lane(name)

    async def _admit_egress(self, endpoint, params):
        # Only join a read while the outbound gate is still being acquired.
        # Remove it before any signature generation or transport, even on error.
        scope = _GRID_GET.get()
        ticket = scope[3].get("join") if scope else None
        if ticket is not None and ticket[0] == getattr(self, "_read_generation", 0):
            self._unsent_reads[endpoint] = ticket
        try:
            await super()._admit_egress(endpoint, params)
        except egress_budget.Deferred as exc:
            raise QuotaDeferred('shared_egress', endpoint=endpoint) from exc
        finally:
            if ticket is not None and self._unsent_reads.get(endpoint) is ticket:
                self._unsent_reads.pop(endpoint)

    async def _request_once(self, method, endpoint, params=None, signed=True):
        if method.upper() != 'GET':
            self._read_generation = getattr(self, '_read_generation', 0) + 1
            self._unsent_reads = {}
        if (method != 'GET' or not signed or params or _PRIORITY.get() != 'normal'
                or getattr(self, 'observer_read_only', False) or self.use_unified_account
                or endpoint not in ('/fapi/v1/openOrders', '/fapi/v1/openAlgoOrders',
                                    '/fapi/v3/account', '/fapi/v1/accountConfig')):
            return await self._budgeted_attempt(method, endpoint, params, signed)
        if not hasattr(self, '_unsent_reads'):
            self._unsent_reads = {}
        existing = self._unsent_reads.get(endpoint)
        if existing is not None:
            existing[2] = True
            ok, result = await asyncio.shield(existing[1])
            if ok:
                return deepcopy(result)
            if result is not None:
                raise result
            # Leader cancelled before sending. Apply full admission independently.
        ready = asyncio.get_running_loop().create_future()
        ticket = [getattr(self, '_read_generation', 0), ready, False]
        try:
            result = await self._budgeted_attempt(method, endpoint, params, signed, ticket)
            ready.set_result((True, deepcopy(result) if ticket[2] else result))
            return result
        except BaseException as exc:
            ready.set_result((False, exc if isinstance(exc,Exception) else None))
            raise

    async def _budgeted_attempt(self, method, endpoint, params, signed, join=None):
        observer=getattr(self,'observer_read_only',False)
        priority=None if observer else _PRIORITY.get()
        protected_write=(method.upper()=='DELETE' or (method.upper()=='POST' and
            (str((params or {}).get('closePosition',False)).lower()=='true' or
             str((params or {}).get('reduceOnly',False)).lower()=='true')))
        if protected_write and not observer:priority='protection'
        budget=self.request_budget;weight=request_weight(method,endpoint,params)
        if not observer and budget.clock()<budget.hard_cooldown_until:
            if method.upper()=='GET':
                raise ExchangeReadUnavailable('official_hard_backoff',endpoint=endpoint,http_status=budget.last_http_status)
            exc=QuotaDeferred('official_hard_backoff',endpoint=endpoint,method=method)
            exc.hard_backoff=True
            raise exc
        try:
            ticket=await budget.acquire(weight,priority=priority,wait=False,track_ip=True)
        except QuotaDeferred as exc:
            exc.endpoint=endpoint.split('?',1)[0];exc.method=method.upper()
            raise
        metric=(budget.clock(),endpoint.split('?',1)[0],weight)
        self._recent_requests.append(metric)
        status_token=_HTTP_STATUS.set(None)
        ip_token=_IP_TICKET.set(ticket)
        try:
            timing = {"join":join} if join else {}
            scope = None
            if method.upper() == 'GET':
                base = self.base_url
                if (not signed and self.use_unified_account and not endpoint.startswith('/papi/')
                        and self._get_endpoint(endpoint) == endpoint):
                    base = 'https://fapi.binance.com'
                timing['start'] = time.monotonic()
                scope = (URL(base).origin(), signed, self._generate_signature, timing)
            token = _GRID_GET.set(scope)
            try:
                result=await super()._request_once(method,endpoint,params,signed)
            finally:
                _GRID_GET.reset(token)
            budget.complete(ticket)
            return result
        except QuotaDeferred:
            for index,row in enumerate(self._recent_requests):
                if row is metric:
                    del self._recent_requests[index]
                    break
            budget.release_unsent(ticket)
            raise
        except Exception as exc:
            code=exc.code if isinstance(exc,BinanceAPIError) else None
            if code == -1021 and 'sent' in timing:
                logging.getLogger(__name__).warning(
                    'grid signed GET -1021 before_send_ms=%d after_send_ms=%d',
                    round(1000*(timing['sent']-timing['start'])),
                    round(1000*(time.monotonic()-timing['sent'])))
            if code==-1003:
                budget.hard_cooldown_until=max(budget.hard_cooldown_until,budget.clock()+60)
            status=getattr(exc,'status_code',None) or getattr(exc,'status',None) or _HTTP_STATUS.get()
            if observer and method.upper() == 'GET' and status in (418, 429):
                # The gateway can throttle without returning a Binance error
                # code. Preserve longer Retry-After values from the HTTP hook.
                headers = getattr(exc, 'headers', None) or {}
                budget.observe(status, headers if hasattr(headers, 'items') else {})
                raise GridObserverDeferred('observer HTTP quota exhausted') from None
            transient=(code in (-1003,-1001,-1007) or status in (418,429,500,502,503,504)
                       or isinstance(exc,(asyncio.TimeoutError,aiohttp.ClientConnectionError)))
            if method.upper()=='GET' and not observer and transient:
                raise ExchangeReadUnavailable(type(exc).__name__,api_code=code,endpoint=endpoint,http_status=status) from None
            raise
        finally:
            _HTTP_STATUS.reset(status_token)
            _IP_TICKET.reset(ip_token)


class GridObserverDeferred(RuntimeError):
    """The observer must leave request weight available for execution."""

    status_code = None  # Observer scheduling is not an HTTP response.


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
        except QuotaDeferred as exc:
            raise GridObserverDeferred('grid observer budget deferred') from None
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


def admit_work(exchange, weight, stage):
    """Avoid spending a partial read batch when a complete operation cannot fit."""
    client=getattr(exchange,'client',None)
    if not isinstance(client,GridBinanceClient):return True
    budget=client.request_budget
    if budget.has_capacity(weight,priority='normal'):return True
    notices=getattr(client,'_work_admission_notices',None)
    if notices is None:client._work_admission_notices=notices={}
    now=budget.clock()
    if now-notices.get(stage,float('-inf'))>=30:
        logging.getLogger(__name__).info('grid work awaiting request budget: stage=%s budget=%s',
                                         stage,budget.diagnostics(weight,'normal'))
        notices[stage]=now
    return False
