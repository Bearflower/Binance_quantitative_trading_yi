"""HRS GET response classification on the existing bounded read retry path."""
from aiohttp import ContentTypeError
import aiohttp
import asyncio
import re
import os

from shared.binance_api import BinanceAPIError, BinanceClient
from . import historical_read_budget


class HrsReadResponseError(BinanceAPIError):
    def __init__(self, status, content_type):
        self.status_code = status
        self.content_type = (content_type if len(content_type) <= 127 and re.fullmatch(
            r'[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+', content_type) else 'non-json')
        # The shared reader already retries5xx and rejects4xx. Unexplained
        # success/redirect HTML remains non-retryable; it never becomes data.
        code = status if 500 <= status < 600 else -9999
        super().__init__(code, f'HRS GET returned non-JSON response (HTTP {status}, type={self.content_type})')


class HrsBinanceClient(BinanceClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entry_capture_slot = os.getenv('HRS_ENTRY_PROTOCOL_SLOT')
        self.entry_capture_account_id = os.getenv('TRADE_ACCOUNT_ID', 'default')

    def historical_budget(self, url):
        return historical_read_budget.for_url(url)

    async def _init_session(self):
        # Same constructor settings as the exact reviewed production base;
        # only the response metadata observer is added.
        if self.session is None or self.session.closed:
            trace = aiohttp.TraceConfig()
            trace.on_request_end.append(self._observe_history_response)
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), trace_configs=[trace],
                headers={'X-MBX-APIKEY':self._api_key, 'Content-Type':'application/json'})

    async def _observe_history_response(self, session, context, params):
        self.historical_budget(str(params.url)).observe(params.response.status, params.response.headers)

    async def _request(self, method, endpoint, params=None, signed=True, **kwargs):
        operation = super()._request(method, endpoint, params, signed, **kwargs)
        if not historical_read_budget.history_weight(method, endpoint):
            return await operation
        try:
            # The public bound also covers inherited retries and queueing.
            return await asyncio.wait_for(operation, timeout=historical_read_budget.MAX_WAIT_SECONDS)
        except asyncio.TimeoutError:
            raise BinanceAPIError(-1003, 'HRS history request budget exhausted; evidence remains incomplete') from None

    async def _admitted_history(self, method, endpoint, params, signed, weight):
        url = self.base_url + (self._get_endpoint(endpoint) if signed else endpoint)
        budget = self.historical_budget(url)
        async with budget.lock:
            await budget.admit(weight, url)
            return await super()._request_once(method, endpoint, params, signed)

    async def get_account_info(self):
        account = await super().get_account_info()
        if self.use_unified_account is False:
            config = await self._request("GET", "/fapi/v1/accountConfig", signed=True)
            if not isinstance(config, dict):
                raise ValueError("classic_account_config_missing")
            account["accountConfig"] = {k: config.get(k) for k in
                                        ("canTrade", "dualSidePosition", "multiAssetsMargin")}
        return account

    async def _request_once(self, method, endpoint, params=None, signed=True):
        from .entry_capture import enforce_transport
        params = dict(params or {})
        enforce_transport(self, method, endpoint, params)
        try:
            weight = historical_read_budget.history_weight(method, endpoint)
            if weight:
                try:
                    return await asyncio.wait_for(
                        self._admitted_history(method, endpoint, params, signed, weight),
                        timeout=historical_read_budget.MAX_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    raise BinanceAPIError(-1003, 'HRS history request budget exhausted; evidence remains incomplete') from None
            return await super()._request_once(method, endpoint, params, signed)
        except BinanceAPIError as exc:
            original = exc.__context__
            if (method.upper() != 'GET' or exc.code != -9999
                    or not isinstance(original, ContentTypeError)):
                raise
            # aiohttp retains the real HTTP status in ContentTypeError. Do not
            # log its request_info, signed URL, response body or headers.
            status = original.status
            if type(status) is not int or not 100 <= status <= 599:
                raise
            content_type = getattr(original, 'headers', {}).get('Content-Type', '') if original.headers else ''
            content_type = str(content_type).split(';', 1)[0].strip().lower()
            if not content_type:
                content_type = 'non-json'
            raise HrsReadResponseError(status, content_type) from exc
