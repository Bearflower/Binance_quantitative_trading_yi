"""Pace HRS history pages only; preserve trading/protection request priority.

Headers observe shared IP use, but this process-local budget is not a distributed
rate limiter. No response cache, evidence reinterpretation or automatic replay.
"""
import asyncio
import math
import time
import weakref
from urllib.parse import urlsplit

from shared import binance_api
from shared.binance_api import BinanceAPIError

SOFT_IP_WEIGHT = 1800
WEIGHT_PER_SECOND = 15.0
MAX_WAIT_SECONDS = 75.0
_BUDGETS = weakref.WeakKeyDictionary()
_HISTORY = {'/fapi/v1/userTrades':5, '/papi/v1/um/userTrades':5,
            '/fapi/v1/income':30, '/papi/v1/um/income':30}


def history_weight(method, endpoint):
    return _HISTORY.get(endpoint, 0) if method.upper() == 'GET' else 0


def for_url(url):
    budgets = _BUDGETS.setdefault(asyncio.get_running_loop(), {})
    return budgets.setdefault(urlsplit(url).netloc, HistoricalReadBudget())


class HistoricalReadBudget:
    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.lock = asyncio.Lock()
        self.clock, self.sleep = clock, sleep
        self.blocked_until = 0.0
        self.next_request = 0.0

    def observe(self, status, headers):
        """Nonblocking response metadata only; never slow protection traffic."""
        now = self.clock()
        headers = {str(k).lower():v for k,v in headers.items()}
        delay = 120.0 if status == 418 else 60.0 if status == 429 else 0.0
        if status in (418,429):
            try:
                retry = float(headers.get('retry-after',''))
                if math.isfinite(retry) and retry > 0:delay = max(delay,retry)
            except (TypeError,ValueError):pass
        try:
            if int(headers.get('x-mbx-used-weight-1m','')) >= SOFT_IP_WEIGHT:
                delay = max(delay,60.0)
        except (TypeError,ValueError):pass
        if delay:self.blocked_until = max(self.blocked_until,now+delay+1.0)

    async def admit(self, weight, url=''):
        deadline = self.clock()+MAX_WAIT_SECONDS
        while True:
            now = self.clock()
            guard = getattr(binance_api,'binance_cooldown',None)
            cooldown = guard.remaining(url) if guard is not None and url else 0.0
            wait = max(self.blocked_until-now,self.next_request-now,
                       cooldown+1.0 if cooldown > 0 else 0.0)
            if wait <= 0:
                self.next_request = now+weight/WEIGHT_PER_SECOND
                return
            if now+wait > deadline:
                raise BinanceAPIError(-1003,'HRS history request budget exhausted; evidence remains incomplete')
            await self.sleep(wait)
