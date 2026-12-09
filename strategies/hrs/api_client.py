"""HRS GET response classification on the existing bounded read retry path."""
from aiohttp import ContentTypeError
import aiohttp
import re
import os
import time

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


class HrsLocalBudgetExhausted(BinanceAPIError):
    """本地历史读取预算耗尽（admit 主动让路），非交易所限流，不可重试。

    retry_on_failure 对 retryable=False 的异常会记 info 级并直接抛出，
    避免触发 exchange 429/-1003 才需要的冷却与告警路径。
    error code 保持 -1003 以匹配现有测试断言。
    """
    retryable = False

    def __init__(self, message: str):
        super().__init__(-1003, message)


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
                headers={'X-MBX-APIKEY': self._api_key, 'Content-Type': 'application/json'})

            # 冷连接重签闭包工厂：在连接已建立后重设 timestamp + signature。
            # 重签后 signature 必须是 query 最后一个参数、timestamp 紧随其前（倒数第二），
            # 保持 Binance 签名参数顺序（依赖 Python 3.7+ dict 插入序）。
            # 只在首次创建 session 时装载一次；重复调用不会重复建类。
            self._install_signed_request()

    def _install_signed_request(self):
        """闭包工厂：为 self.session 注入 HrsSignedRequest 子类。

        实现参考 shared/accounting/equity_bridge.py:_sign_identity_at_transport，
        但 HRS 不对 endpoint 做白名单限制——只要是 signed GET、origin 匹配且
        query 同时含 signature+timestamp，就在连接建立后重签。

        重签逻辑抽成 HrsSignedRequest._resign_signed_get 纯方法，
        便于单元测试（不依赖真实网络/连接）。

        重签后 signature 必须是 query 最后一个参数、timestamp 紧随其前（倒数第二），
        保持 Binance 签名参数顺序；此处依赖 Python 3.7+ dict 插入序。
        """
        import yarl

        captured_client = self
        captured_origin = yarl.URL(self.base_url).origin()

        class HrsSignedRequest(aiohttp.ClientRequest):
            @staticmethod
            def _resign_signed_get(client, method, url):
                """纯方法：若该请求需要重签，返回新 URL；否则返回 None。

                - method!='GET' → None（写请求不重签）
                - url.origin() != client.base_url.origin() → None（跨域不重签）
                - query 无 signature 或 timestamp → None（public 端点不重签）
                - query 有重复 key → None（保持现状，不抛 ValueError 阻断请求）
                否则返回重签后的新 yarl.URL（timestamp=当前毫秒、signature 重算）。

                Python 3.7+ dict 保持插入序：原 query 键顺序保留，timestamp 追加到
                倒数第二、signature 追加到最后——与 Binance 签名参数顺序一致。
                """
                if method != 'GET':
                    return None
                if url.origin() != captured_origin:
                    return None
                pairs = list(url.query.items())
                params = dict(pairs)
                if len(params) != len(pairs):
                    # 重复 key：保持现状不阻断
                    return None
                if 'signature' not in params or 'timestamp' not in params:
                    return None
                params.pop('signature')
                params['timestamp'] = int(time.time() * 1000)
                params['signature'] = client._generate_signature(params)
                return url.with_query(params)

            async def send(self, connection):
                new_url = self._resign_signed_get(captured_client, self.method, self.url)
                if new_url is not None:
                    self.url = new_url
                return await super().send(connection)

        self.session._request_class = HrsSignedRequest

    async def _observe_history_response(self, session, context, params):
        self.historical_budget(str(params.url)).observe(params.response.status, params.response.headers)

    async def _request(self, method, endpoint, params=None, signed=True, **kwargs):
        # 历史 GET 在 _request_once 内已进入 _admitted_history + admit 自带 deadline；
        # 外层不再包 wait_for，避免双层时间语义套娃。直接透传到基类。
        return await super()._request(method, endpoint, params, signed, **kwargs)

    async def _admitted_history(self, method, endpoint, params, signed, weight):
        url = self.base_url + (self._get_endpoint(endpoint) if signed else endpoint)
        budget = self.historical_budget(url)
        async with budget.lock:
            # 锁等待不计入 admit 内部 75s deadline。
            # 这里对 budget.admit 单独 try：捕获本地 -1003（code==-1003）并转为
            # HrsLocalBudgetExhausted(retryable=False)，让 retry_on_failure 不重试且
            # 记 info 级。真实交易所 -1003/429/418 来自 super()._request_once，
            # 在 try 之外，天然保留冷却与告警路径。
            try:
                await budget.admit(weight, url)
            except BinanceAPIError as exc:
                if exc.code == -1003:
                    # 本地预算耗尽，message 保留 budget 关键字以兼容既有测试断言
                    raise HrsLocalBudgetExhausted(
                        f'HRS history request budget exhausted (local); evidence remains incomplete'
                    ) from exc
                raise
            # 真实交易所调用：在 try 之外，不被本地预算异常捕获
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
                # 内层不再包 wait_for；admit 自身已带 75s deadline。
                return await self._admitted_history(method, endpoint, params, signed, weight)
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
