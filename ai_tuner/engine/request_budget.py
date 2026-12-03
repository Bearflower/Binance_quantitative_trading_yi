"""AI-only request admission; no financial-data cache and no automatic replay.

All clients in this event loop share per-host pacing and observed IP headroom.
Other containers remain independent: this is not a distributed IP rate limiter.
Admission happens before the base client signs a request. Genuine exchange
errors still propagate, and evidence freshness/coverage rules remain unchanged.
"""
from __future__ import annotations

import asyncio
import math
import time
import weakref
from urllib.parse import urlsplit

import aiohttp
import structlog

from shared import binance_api
from shared.binance_api import BinanceAPIError, BinanceClient
from shared.readonly_client import ReadOnlyBinanceClient

logger = structlog.get_logger(__name__)
# Operational headroom, not an investment/risk acceptance threshold. The incident
# reported a 2400/min IP limit. Pause AI at 1800, leaving room for trading clients.
SOFT_IP_WEIGHT = 1800
MAX_WAIT_SECONDS = 75.0
_BUDGETS = weakref.WeakKeyDictionary()


def legacy_cooldown_remaining(url):
    """Honor the deployed transport guard too, when present in the base image."""
    guard = getattr(binance_api, 'binance_cooldown', None)
    return guard.remaining(url) if guard is not None else 0.0


class RequestBudget:
    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.lock = asyncio.Lock()
        self.clock, self.sleep = clock, sleep
        self.blocked_until = 0.0
        self.next_request = 0.0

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
            if weight >= SOFT_IP_WEIGHT:
                # A full minute from observation avoids reliance on client/server
                # clock agreement or a stale Date header. Never clear a longer ban.
                delay = max(delay, 60.0)
        except (TypeError, ValueError):
            pass
        if delay:
            self.blocked_until = max(self.blocked_until, now + delay + 1.0)

    async def admit(self, url=''):
        deadline = self.clock() + MAX_WAIT_SECONDS
        logged = False
        while True:
            now = self.clock()
            cooldown = legacy_cooldown_remaining(url) if url else 0.0
            wait = max(self.blocked_until - now, self.next_request - now,
                       cooldown + 1.0 if cooldown > 0 else 0.0)
            if wait <= 0:
                self.next_request = now + .25
                return
            if now + wait > deadline:
                raise BinanceAPIError(-1003, 'AI 请求预算等待超时；保留数据缺口，下次采样重试')
            if wait >= 1 and not logged:
                logger.info('AI 采样请求等待 IP 预算恢复', host=urlsplit(url).netloc,
                            wait_seconds=round(wait, 2))
                logged = True
            await self.sleep(wait)


class _BudgetedRequests:
    async def _request(self, method, endpoint, params=None, signed=True, **kwargs):
        operation = super()._request(method, endpoint, params, signed, **kwargs)
        if method.upper() != 'GET':
            return await operation
        # Bound the PUBLIC call too: inherited transient-error retries must not
        # obtain a fresh 75s budget on every transport attempt.
        return await asyncio.wait_for(operation, timeout=MAX_WAIT_SECONDS)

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
            trace.on_request_end.append(self._observe_response)
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), trace_configs=[trace],
                headers={'X-MBX-APIKEY': self._api_key,
                         'Content-Type': 'application/json'})

    async def _observe_response(self, session, context, params):
        self.request_budget(str(params.url)).observe(
            params.response.status, params.response.headers)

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
            timeout=MAX_WAIT_SECONDS)

    async def _admitted_read(self, budget, url, method, endpoint, params, signed):
        async with budget.lock:
            await budget.admit(url)
            return await super()._request_once(method, endpoint, params, signed)


class BudgetedBinanceClient(_BudgetedRequests, BinanceClient):
    """AI runtime client; existing write safety boundaries remain in base."""


class BudgetedReadOnlyBinanceClient(_BudgetedRequests, ReadOnlyBinanceClient):
    """Evidence client retaining the original fail-closed write prohibition."""
