"""
币安API封装
提供统一的API调用接口，包含频率控制、错误重试等
支持普通合约账户和PM账户（Portfolio Margin）
"""
import asyncio
import math
import os
import time
import uuid
from typing import Dict, List, Optional, Any
from decimal import Decimal, InvalidOperation
import aiohttp
from aiohttp import ContentTypeError
import hmac
import hashlib
from urllib.parse import urlencode
import structlog

from . import egress_budget
from .accounting.classic_algo_intents import ClassicAlgoIntents
from .binance_account_mode import configured_pm
from .utils import retry_on_failure
from .order_submission_authorization import OrderIdentity, execute_once, AmbiguousAck as _AmbiguousWriteResponse
from .api_retry_config import get_api_retry, is_api_retry_enabled


logger = structlog.get_logger()

# 不可重试的币安API错误码（API常量，非业务参数）
# 这些错误无论重试多少次都不会自动恢复
_NON_RETRYABLE_ERROR_CODES = {-2011, -2013, -2019, -2021, -2022, -4108, -4136, -4507, -9999}  # -2011/-2013=订单不存在（已成交或已撤销）, -4108=交割/结算中, -4136=PM账户不支持STOP+closePosition, -4507=限价超出触发价倍数上限, -9999=废弃API端点
# 注：-1003（Too Many Requests）不在此处集合，交由"进程级冷却"拦截后续重试


# ============ 进程级全局限流冷却（2026-12-07 新增） ============
class GlobalRateLimitCooldown:
    """进程级共享限流冷却。

    当任一 BinanceClient 实例触发 429/418/响应体 -1003 时，
    冷却截止时间以 time.monotonic 记录在此；本进程内所有实例
    在发起真实 HTTP 请求前会统一等待冷却结束，避免在交易所
    限流窗口里密集重试。

    为便于单元测试，构造函数接受可注入时钟 callable（默认 time.monotonic）。
    并发安全：所有对 _deadline 的写入均由 asyncio.Lock 保护。
    """

    def __init__(self, clock=None):
        self._clock = clock if clock is not None else time.monotonic
        # 截止时间：None 表示未触发；否则为 monotonic 绝对秒数
        self._deadline: Optional[float] = None
        # Python 3.10+ 已移除 asyncio.Lock 的 loop 参数，这里不传以兼容 3.9/3.10/3.11
        self._lock = asyncio.Lock()

    async def set_cooldown(self, seconds: float, source: str = "") -> None:
        """设置新的冷却秒数（相对于当前单调时间）。

        入参 <=0 / isfinite 非法 / None 直接跳过，避免写进负值或 nan 造成解封。
        多协程同时命中限流时采用 max(旧值, 新值) 策略，防止冷却被并发缩短。
        """
        if seconds is None or seconds <= 0 or not math.isfinite(float(seconds)):
            return
        async with self._lock:
            now = self._clock()
            candidate = now + float(seconds)
            prior = self._deadline
            if prior is None or candidate > prior:
                self._deadline = candidate
            # 日志在锁内取快照，避免读到并发更新的值
            snapshot = self._deadline
        logger.warning(
            "触发币安限流冷却",
            source=source or "unknown",
            seconds=round(float(seconds), 2),
            deadline_monotonic=round(snapshot, 3),
        )

    async def wait_if_needed(self) -> None:
        """若当前处于冷却期则循环等待到截止时间（支持睡眠期间被延长的并发场景）。"""
        while True:
            remaining = self._remaining_seconds()
            if remaining <= 0:
                return
            logger.info("进程级限流冷却中，等待", wait_seconds=round(remaining, 2))
            await asyncio.sleep(remaining)

    def _remaining_seconds(self) -> float:
        """返回剩余秒数；<=0 表示未触发或已过期。纯读取（monotonic 原子读）。"""
        deadline = self._deadline
        if deadline is None:
            return 0.0
        now = self._clock()
        return deadline - now


# 模块级单例，供所有 BinanceClient 实例共享
_global_cooldown = GlobalRateLimitCooldown()


def _parse_retry_after(headers) -> Optional[float]:
    """从 HTTP 响应头解析 Retry-After（单位秒）；非法值返回 None。"""
    if headers is None:
        return None
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _default_cooldown_seconds() -> float:
    """读取配置的兜底冷却秒数；缺失/非法时回落 60.0（与 _DEFAULTS 保持一致）。"""
    fallback = 60.0
    try:
        value = get_api_retry().get("rate_limit_default_cooldown_seconds", fallback)
        seconds = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(seconds) or seconds <= 0:
        return fallback
    return seconds


def _coerce_rate_limit_code(value) -> Optional[int]:
    """把响应体/状态码中的候选值归一化为 int；None 或非数值字符串返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        # bool 是 int 子类，这里严格排除避免 True/False 被当作 1/0
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _is_risk_reduction_request(method: str, params: Optional[Dict]) -> bool:
    """判定是否为风险降低类请求（平仓/止损/撤单）。

    规则：DELETE 方法（撤单）/ reduceOnly / closePosition 参数为真或字符串 'true'。
    交易安全优先：冷却期间这类请求豁免进程级全局冷却，避免交易所限流窗口内
    因为等待冷却而延迟撤单/平仓，导致敞口扩大的风险。
    """
    if method and method.upper() == "DELETE":
        return True
    if not params:
        return False
    reduce_only = params.get("reduceOnly")
    if reduce_only is True or (isinstance(reduce_only, str) and reduce_only.lower() == "true"):
        return True
    close_pos = params.get("closePosition")
    if close_pos is True or (isinstance(close_pos, str) and close_pos.lower() == "true"):
        return True
    return False


async def _apply_rate_limit_cooldown(headers, source: str) -> None:
    """根据响应头设置进程级冷却：优先 Retry-After，缺失/非法走配置兜底。"""
    retry_after = _parse_retry_after(headers)
    seconds = retry_after if retry_after is not None else _default_cooldown_seconds()
    await _global_cooldown.set_cooldown(seconds, source=source)


async def _raise_with_rate_limit_cooldown(code_val, status_val, headers, msg: str) -> None:
    """若命中限流信号则设置进程级冷却，然后抛 BinanceAPIError。

    限流信号：HTTP 429/418 或归一化后的响应体错误码等于 -1003（支持字符串 "-1003"）。
    """
    normalized_code = _coerce_rate_limit_code(code_val)
    is_rate_limited = (
        status_val in _RATE_LIMIT_HTTP_STATUSES
        or normalized_code == _RATE_LIMIT_ERROR_CODE
    )
    if is_rate_limited:
        source = f"HTTP {status_val}/code {normalized_code}"
        await _apply_rate_limit_cooldown(headers, source=source)
    raise BinanceAPIError(code_val, msg)


# 触发进程级冷却的 HTTP 状态码集合
_RATE_LIMIT_HTTP_STATUSES = (429, 418)
# 触发进程级冷却的 Binance 响应体错误码（Too Many Requests）
_RATE_LIMIT_ERROR_CODE = -1003



# 写请求“结果未知”的异常：网络超时/连接中断，不能据此断定交易所未受理（R02-F3）
_UNKNOWN_RESULT_EXCEPTIONS = (
    aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, ConnectionError,
    _AmbiguousWriteResponse,
)
_ALGO_WRITE_ENDPOINTS = {"/fapi/v1/algoOrder", "/papi/v1/um/algo/order"}
_ORDER_WRITE_ENDPOINTS = _ALGO_WRITE_ENDPOINTS | {"/fapi/v1/order", "/papi/v1/um/order"}
_CONDITIONAL_TYPES = {"STOP", "TAKE_PROFIT", "STOP_MARKET", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET"}


class BinanceAPIError(Exception):
    """币安API异常"""
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class LocalOrderValidationError(ValueError):
    """Order arguments rejected before an exchange write is attempted."""


class PreSubmissionError(Exception):
    """Conditional order failed before the exchange POST was attempted."""


def _position_rows(data: Any) -> List[Dict]:
    if not isinstance(data, list):
        raise ValueError("仓位快照缺少持仓列表")
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or not row["symbol"]:
            raise ValueError("仓位快照缺少交易对")
        try:
            amount = Decimal(str(row["positionAmt"]))
        except (KeyError, InvalidOperation) as exc:
            raise ValueError("仓位快照缺少有效数量") from exc
        if not amount.is_finite():
            raise ValueError("仓位快照数量无效")
    return data


def _validate_position_risk(data, symbol, classic):
    rows = _position_rows(data)
    if symbol and any(row["symbol"] != symbol for row in rows):
        raise ValueError("仓位响应交易对与请求不符")
    if classic and not rows:
        raise ValueError("经典合约 positionRisk V2 缺少持仓行，无法确认空仓")
    return rows


async def symbol_has_zero_position(exchange, symbol: str) -> bool:
    """在两个签名仓位接口上交叉确认无敞口。"""
    scoped = _position_rows(await exchange.get_position(symbol))
    if any(row["symbol"] != symbol or Decimal(str(row["positionAmt"])) != 0 for row in scoped):
        return False
    all_positions = _position_rows(await exchange.get_position())
    # 经典 positionRisk V2 含零仓行；PM 可省略零仓，须用独立账户快照共同核实。
    if getattr(exchange, "use_unified_account", True) is False:
        if not scoped or not any(row["symbol"] == symbol for row in all_positions):
            return False
    account = _position_rows(await exchange.get_um_account_positions())
    if any(row["symbol"] == symbol and Decimal(str(row["positionAmt"])) != 0
           for inventory in (all_positions, account) for row in inventory):
        return False
    return True


async def symbol_is_confirmed_flat(exchange, symbol: str) -> bool:
    """同时确认零敞口和两类空挂单。"""
    if not await symbol_has_zero_position(exchange, symbol):
        return False
    ordinary = await exchange.get_open_orders(symbol)
    algos = await exchange.get_open_algo_orders(symbol)
    return ordinary == [] and algos == []


class UnknownOrderResultError(Exception):
    """写请求结果未知异常（R02-F3）

    表示下单/写请求在“结果未知”（超时、连接中断）后，且按 newClientOrderId 核对
    也无法确认交易所是否受理。此异常语义为「不得盲目重发」，由上层决定后续处置
    （重查、告警或人工介入），避免同一次交易意图在交易所侧产生多笔订单。
    """

    def __init__(
        self,
        method: str,
        endpoint: str,
        *,
        symbol: Optional[str] = None,
        client_order_id: Optional[str] = None,
        original_error: Optional[Exception] = None,
    ):
        self.method = method
        self.endpoint = endpoint
        self.symbol = symbol
        self.client_order_id = client_order_id
        self.original_error = original_error
        detail = f"clientOrderId={client_order_id}" if client_order_id else "无幂等标识"
        super().__init__(
            f"写请求结果未知（{method} {endpoint}, symbol={symbol}, {detail}）: {original_error}"
        )


class RateLimiter:
    """频率控制器"""
    
    def __init__(self, max_requests: int = 1200, window: int = 60):
        self.max_requests = max_requests
        self.window = window
        self.requests = []
    
    async def acquire(self):
        """获取请求许可"""
        now = time.time()
        
        self.requests = [r for r in self.requests if now - r < self.window]
        
        if len(self.requests) >= self.max_requests:
            wait_time = self.window - (now - self.requests[0])
            logger.warning(f"频率限制，等待 {wait_time:.2f} 秒")
            await asyncio.sleep(wait_time)
        
        self.requests.append(now)


class BinanceClient:
    """币安API客户端，支持普通合约账户和PM账户"""
    
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        base_url: str = None,
        use_unified_account: Optional[bool] = None
    ):
        if not api_key or not api_key.strip():
            raise ValueError("API密钥不能为空")
        if not api_secret or not api_secret.strip():
            raise ValueError("API密钥不能为空")
        
        self._api_key = api_key.strip()
        self._api_secret = api_secret.strip()
        self.testnet = testnet
        if use_unified_account is None:
            use_unified_account = configured_pm()
        self.use_unified_account = use_unified_account
        
        if base_url:
            self.base_url = base_url
        elif testnet:
            self.base_url = "https://testnet.binancefuture.com"
        elif use_unified_account:
            self.base_url = "https://papi.binance.com"
        else:
            self.base_url = "https://fapi.binance.com"
        
        self._market_streams = None
        # Identity-pinned grid roles retain their original environment across restarts.
        ws_default = "1" if os.getenv("STRATEGY_NAME") == "grid" else "0"
        if not testnet and not base_url and os.getenv("BINANCE_PUBLIC_MARKET_WS", ws_default) == "1":
            from .public_market_ws import MarketStreams
            self._market_streams = MarketStreams(os.getenv("STRATEGY_NAME", ""))
        self.rate_limiter = RateLimiter()
        self.session: Optional[aiohttp.ClientSession] = None
        self.trade_logger = None  # 统一交易记录器，由外部注入
        
        # 精度信息缓存
        self._symbol_precision_cache: Dict[str, Dict] = {}
        
        logger.info(
            "币安客户端初始化",
            testnet=testnet,
            base_url=self.base_url,
            use_unified_account=use_unified_account,
        )
    
    @property
    def api_key(self) -> str:
        if len(self._api_key) <= 8:
            return '*' * len(self._api_key)
        masked_length = len(self._api_key) - 8
        return f"{self._api_key[:4]}{'*' * masked_length}{self._api_key[-4:]}"
    
    @property
    def api_secret(self) -> str:
        if len(self._api_secret) <= 8:
            return '*' * len(self._api_secret)
        masked_length = len(self._api_secret) - 8
        return f"{self._api_secret[:4]}{'*' * masked_length}{self._api_secret[-4:]}"
    
    def _get_endpoint(self, standard_endpoint: str) -> str:
        """
        根据账户类型获取正确的API端点
        
        PM账户使用 /papi/v1/um/* 端点（仅限签名请求）
        普通账户使用 /fapi/v1/* 端点
        
        注意：
        - 对于 PM 独有的端点（如 /papi/v1/um/algo/order 条件单），
          调用方应直接传入正确的 papi 端点，本方法会直接返回不做映射。
        - 公共市场数据端点（ticker/price, klines, depth 等）在 PM API 上不存在，
          不应在此映射，调用方应直接使用 fapi 域名。
        """
        if not self.use_unified_account:
            return standard_endpoint
        
        # 如果端点已经是 PM 格式（如 /papi/v1/um/algo/order），直接返回，无需映射
        # 这避免了将 PM 独有端点误映射为普通端点的问题
        if standard_endpoint.startswith("/papi/"):
            return standard_endpoint
        
        # 注意：仅映射签名请求（交易/账户）端点
        # 公共市场数据端点（ticker/price, klines, depth 等）不应映射，
        # 因为它们不存在于 PM API（返回 404 HTML），应继续使用 fapi 域名
        endpoint_map = {
            # ----- 签名请求端点（交易/账户）：PM 账户需要映射到 papi -----
            "/fapi/v2/balance": "/papi/v1/um/account",
            "/fapi/v1/income": "/papi/v1/um/income",
            "/fapi/v1/userTrades": "/papi/v1/um/userTrades",
            "/fapi/v1/allOrders": "/papi/v1/um/allOrders",
            "/fapi/v1/allAlgoOrders": "/papi/v1/um/algo/allAlgoOrders",
            "/fapi/v1/openOrders": "/papi/v1/um/openOrders",
            "/fapi/v1/order": "/papi/v1/um/order",
            "/fapi/v2/positionRisk": "/papi/v1/um/positionRisk",
            "/fapi/v1/leverage": "/papi/v1/um/leverage",
            # ----- 非签名公共端点（仅限 PM API 确实存在的）-----
            "/fapi/v1/ping": "/papi/v1/time",
            "/fapi/v1/time": "/papi/v1/time",
        }
        
        return endpoint_map.get(standard_endpoint, standard_endpoint)
    
    async def __aenter__(self):
        await self._init_session()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
    
    async def _init_session(self):
        if self.session is None or self.session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self.session = aiohttp.ClientSession(
                timeout=timeout,
                headers={
                    "X-MBX-APIKEY": self._api_key,
                    "Content-Type": "application/json"
                }
            )
    
    async def close(self):
        streams = getattr(self, "_market_streams", None)
        if streams is not None:
            await streams.close()
        if self.session and not self.session.closed:
            await self.session.close()

    def set_trade_logger(self, trade_logger) -> None:
        """
        设置统一交易记录器

        Args:
            trade_logger: TradeLogger 实例，设置后每次下单成功自动记录到数据库
        """
        self.trade_logger = trade_logger
        logger.info("交易记录器已注入")
    
    def _generate_signature(self, params: Dict[str, Any]) -> str:
        query_string = urlencode(params)
        signature = hmac.new(
            self._api_secret.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        return signature
    
    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        signed: bool = True,
        *,
        idempotency_key: Optional[str] = None,
        idempotent: bool = False,
    ) -> Dict:
        """请求统一入口：读/写分级分发（R02）

        - GET / 幂等 POST（如 set_leverage，`idempotent=True`）/ DELETE（撤单，天然幂等）
          → `_request_read`，按配置对瞬时错误重试（沿用既有重试语义）。
        - 下单 POST 始终使用写路径，结果未知时只按原客户端标识查证。
        """
        streams = getattr(self, "_market_streams", None)
        if (streams is not None and method == "GET" and signed is False and not self.testnet
                and self.base_url in ("https://fapi.binance.com", "https://papi.binance.com")):
            quote = streams.read(endpoint, params)
            if quote is not None:
                return quote
        if not is_api_retry_enabled() and endpoint not in _ORDER_WRITE_ENDPOINTS:
            return await self._request_read(method, endpoint, params, signed)

        if method.upper() != "POST" or (idempotent and endpoint not in _ORDER_WRITE_ENDPOINTS):
            return await self._request_read(method, endpoint, params, signed)

        return await self._request_write(
            method, endpoint, params, signed, idempotency_key=idempotency_key
        )

    async def _request_read(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict],
        signed: bool,
    ) -> Dict:
        """读请求路径：按 api_retry.read 配置对瞬时错误重试（复用 retry_on_failure，避免重复实现）"""
        read_cfg = get_api_retry()["read"]
        retried = retry_on_failure(
            max_retries=int(read_cfg["max_retries"]),
            delay=float(read_cfg["delay_seconds"]),
            backoff=float(read_cfg["backoff"]),
            non_retryable_codes=_NON_RETRYABLE_ERROR_CODES,
        )(self._request_once)
        return await retried(method, endpoint, params, signed)

    async def _request_write(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict],
        signed: bool,
        *,
        idempotency_key: Optional[str] = None,
    ) -> Dict:
        """非幂等写请求路径：默认不重试（R02-F1）

        结果未知时查验普通订单或 Algo 订单，核验失败则保留原客户端标识。
        """
        cfg = get_api_retry()
        symbol = (params or {}).get("symbol")
        is_algo = endpoint in _ALGO_WRITE_ENDPOINTS
        field = "clientAlgoId" if is_algo else "newClientOrderId"
        if endpoint in _ORDER_WRITE_ENDPOINTS:
            params = dict(params or {})
            if idempotency_key:
                params.setdefault(field, idempotency_key)
        wire_id = (params or {}).get(field)
        if endpoint in _ORDER_WRITE_ENDPOINTS and idempotency_key and wire_id != idempotency_key:
            from shared.order_submission_authorization import reject_before_transport
            reject_before_transport(method, endpoint, params or {})
            raise PreSubmissionError("提交与核验客户端标识冲突")
        client_id = idempotency_key or wire_id
        identity = OrderIdentity(symbol, client_id, is_algo) if endpoint in _ORDER_WRITE_ENDPOINTS else None

        async def recover(error):
            if isinstance(error, BinanceAPIError):
                if _coerce_rate_limit_code(error.code) not in (-1000, -1006, -1007, -4116):
                    raise error
            elif not isinstance(error, _UNKNOWN_RESULT_EXCEPTIONS):
                raise error
            logger.warning("写请求结果未知，核查原单", endpoint=endpoint, symbol=symbol,
                           client_id=client_id, error=type(error).__name__)
            if client_id and symbol and cfg["write"]["retry_after_verify"]:
                try:
                    found = await self._verify_write_by_client_id(symbol, client_id, cfg, is_algo)
                    if found is not None:
                        return identity.validate(found, recovered=True) if identity else found
                except Exception as exc:
                    logger.warning("未知写请求核验失败", endpoint=endpoint, error=type(exc).__name__)
            raise UnknownOrderResultError(method, endpoint, symbol=symbol,
                                          client_order_id=client_id, original_error=error) from error

        return await execute_once(
            lambda: self._request_once(method, endpoint, params, signed), recover, identity)

    _trade_lookup_exempt = True

    def _egress_lane(self, name):
        # 保护核验和未知原单不排在历史任务后面，仍遵守原交易所冷却。
        if name in {'order', 'algoOrder', 'openOrders', 'openAlgoOrders', 'positionRisk',
                    'account', 'balance', 'exchangeInfo', 'premiumIndex', 'price', 'listenKey',
                    '24hr', 'depth', 'accountConfig', 'symbolConfig', 'dual'}:
            return 'protection'
        return 'background'

    async def _admit_egress(self, endpoint, params):
        name = endpoint.rsplit('/', 1)[-1]
        lane = self._egress_lane(name)
        if self._trade_lookup_exempt and name == 'userTrades' and params.get('orderId') is not None:
            return
        if lane != 'protection':
            # 完整路径优先；PM 会在传输前重映射路径，保留保守兜底。
            scoped = bool(params.get('symbol'))
            cost = egress_budget.weight(
                name, scoped=scoped,
                endpoint=None if self.use_unified_account else endpoint,
                params=params)
            await egress_budget.admit(cost, priority=lane == 'sampling')

    async def _request_once(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        signed: bool = True,
    ) -> Dict:
        """单次 HTTP 请求（不做任何重试），供读/写路径复用"""
        await self._init_session()

        params = dict(params or {})

        # 进程级全局限流冷却：普通请求在冷却期内统一等待；
        # 风险降低类写请求（撤单/平仓/reduceOnly）豁免——
        # 交易所限流窗口内不能因等待冷却而延迟敞口收敛，交易安全优先。
        if not _is_risk_reduction_request(method, params):
            await _global_cooldown.wait_if_needed()

        await self.rate_limiter.acquire()
        if method.upper() == "GET":
            await self._admit_egress(endpoint, params)
            # 配额事务期间本进程可能收到更长禁令，不能直接放行。
            if _global_cooldown._remaining_seconds() > 0:
                await _global_cooldown.wait_if_needed()
        
        if signed:
            endpoint = self._get_endpoint(endpoint)
            params.pop('signature', None)  # 移除旧签名，避免重试时残留导致签名错误
            params['timestamp'] = int(time.time() * 1000)
            params['signature'] = self._generate_signature(params)
            base_url = self.base_url
        else:
            # 公共端点：PM账户优先使用 papi 域名和映射，无映射时回退到 fapi 域名
            if self.use_unified_account:
                if endpoint.startswith("/papi/"):
                    base_url = self.base_url
                    mapped_endpoint = endpoint
                else:
                    mapped_endpoint = self._get_endpoint(endpoint)
                if mapped_endpoint != endpoint:
                    # 有映射关系，使用 papi 域名
                    base_url = self.base_url  # https://papi.binance.com
                    endpoint = mapped_endpoint
                elif not endpoint.startswith("/papi/"):
                    # 无映射关系（如 exchangeInfo），回退到 fapi 域名
                    base_url = "https://fapi.binance.com"
            else:
                # 普通 USD-M 测试网的公开接口和 listenKey 也必须走测试网。
                # 与签名请求使用同一已选 base_url，避免行情/账户跨环境混用。
                base_url = self.base_url
        
        url = f"{base_url}{endpoint}"
        
        # 调试：记录实际请求的URL（仅对公共非签名端点，不影响性能）
        if not signed and 'openInterest' in endpoint:
            logger.debug(f"API请求URL: {url}", symbol=params.get('symbol', ''), base_url=base_url, endpoint=endpoint)
        
        # Strategy-specific final authorization runs AFTER the last awaited
        # preparation and before the HTTP write. Reduce-only policy belongs to
        # the injected guard; clients without a guard retain existing behavior.
        from shared.order_submission_authorization import (
            authorize_submission, reject_before_transport, mark_transport_started)
        await authorize_submission(method, endpoint, params)
        submit_guard = getattr(self, '_new_risk_submit_guard', None)
        try:
            if submit_guard is not None:
                submit_guard(method, endpoint, params)
        except Exception:
            reject_before_transport(method, endpoint, params)
            raise
        mark_transport_started(method, endpoint, params)
        order_write = method.upper() == "POST" and endpoint in _ORDER_WRITE_ENDPOINTS
        # 307/308 会在客户端内部重发原始 POST。提交之后只能按原标识查询。
        options = {"allow_redirects": False} if order_write else {}
        async with self.session.request(method, url, params=params, **options) as response:
            egress_budget.observe(response.status, getattr(response, 'headers', {}))
            if order_write and (200 < response.status < 400 or response.status >= 500 or response.status == 408):
                raise _AmbiguousWriteResponse(f"下单收到 HTTP {response.status}")
            try:
                data = await response.json()
            except (ContentTypeError, ValueError) as exc:
                if order_write and response.status == 200:
                    raise _AmbiguousWriteResponse("下单成功响应无法解码") from exc
                # HTTP 429 偶尔返回空 body（Binance 官方文档说明），这里兜底设置冷却
                if response.status in _RATE_LIMIT_HTTP_STATUSES:
                    await _apply_rate_limit_cooldown(
                        response.headers, source=f"HTTP {response.status}"
                    )
                raise BinanceAPIError(
                    -9999,
                    f"API返回非JSON格式(type={response.content_type}), 该端点可能已废弃",
                )

            # 检查响应体中的错误码
            # 部分 Binance 端点（如 PM 条件单取消）在 HTTP 200 中返回错误码
            # 注意：有些端点（如 DELETE /papi/v1/um/algo/allOpenOrders）返回 code=200 表示成功
            code = data.get('code', 0) if isinstance(data, dict) else 0
            if order_write and response.status == 200 and _coerce_rate_limit_code(code) is None:
                raise _AmbiguousWriteResponse("订单回执错误码无效")
            if _coerce_rate_limit_code(code) == _RATE_LIMIT_ERROR_CODE and response.status not in _RATE_LIMIT_HTTP_STATUSES:
                egress_budget.observe(response.status, response.headers, limited=True)
            if code not in (0, 200, "0", "200"):
                message = data.get('msg', response.reason) if isinstance(data, dict) else response.reason
                await _raise_with_rate_limit_cooldown(
                    code, response.status, response.headers, message
                )

            if response.status != 200:
                code = data.get('code', response.status) if isinstance(data, dict) else response.status
                message = data.get('msg', response.reason) if isinstance(data, dict) else response.reason
                await _raise_with_rate_limit_cooldown(
                    code, response.status, response.headers, message
                )
            
            if signed and method.upper() == "GET" and endpoint in ("/fapi/v2/positionRisk", "/papi/v1/um/positionRisk"):
                return _validate_position_risk(data, params.get("symbol"), not self.use_unified_account)
            return data

    async def _verify_write_by_client_id(
        self,
        symbol: str,
        client_order_id: str,
        cfg: Dict,
        is_algo: bool = False,
    ) -> Optional[Dict]:
        """写请求结果未知后，按客户端订单号有限次核对（次数/间隔来自配置）"""
        attempts = max(int(cfg["order_verify_max_attempts"]), 1)
        interval = float(cfg["order_verify_interval_seconds"])
        for index in range(attempts):
            if is_algo:
                try:
                    order = await self.get_algo_order(client_algo_id=client_order_id)
                except BinanceAPIError as exc:
                    if exc.code not in (-2011, -2013):
                        raise
                    order = None
            else:
                order = await self.get_order_by_client_id(symbol, client_order_id)
            if order is not None:
                order_key, client_key = ("algoId", "clientAlgoId") if is_algo else ("orderId", "clientOrderId")
                if (order.get("symbol") != symbol or order.get(client_key) != client_order_id
                        or not str(order.get(order_key, "")).isdigit() or int(order[order_key]) <= 0):
                    raise ValueError("核验响应的交易对或订单标识不匹配")
                return order
            if index < attempts - 1:
                await asyncio.sleep(max(interval, 0.0))
        return None

    def _generate_client_order_id(self) -> str:
        """生成稳定幂等标识 newClientOrderId（前缀来自配置，总长不超过 36 字符）"""
        prefix = str(get_api_retry().get("client_order_id_prefix") or "")
        return f"{prefix}{uuid.uuid4().hex}"[:36]
    
    async def get_account_balance(self) -> Dict[str, Decimal]:
        """
        获取账户可用余额

        Returns:
            各币种可用余额字典
        """
        if self.use_unified_account:
            # PM账户使用 /papi/v1/account 获取总可用余额（更可靠）
            data = await self._request("GET", "/papi/v1/account", signed=True)
            # PM账户返回单条记录，包含 totalAvailableBalance
            if isinstance(data, dict):
                total_available = Decimal(str(data['totalAvailableBalance']))
                if not total_available.is_finite():
                    raise ValueError("统一账户可用余额无效")
                return {'USDT': total_available}
        else:
            rows = await self._request("GET", "/fapi/v3/balance", signed=True)
            if not isinstance(rows, list):
                raise ValueError("经典合约余额响应缺少资产列表")
            balances = {}
            for row in rows:
                amount = Decimal(str(row["availableBalance"]))
                if not amount.is_finite():
                    raise ValueError("经典合约可用余额无效")
                if amount > 0:
                    balances[row["asset"]] = amount
            return balances

        data = await self._request("GET", "/papi/v1/balance", signed=True)

        balance = {}
        for item in data:
            asset = item['asset']
            # 按优先级尝试多个字段名（兼容不同账户类型）
            available_raw = (
                item.get('availableBalance')
                or item.get('umWalletBalance')
                or item.get('totalWalletBalance')
                or item.get('balance')
                or item.get('free')
            )
            if available_raw is None:
                logger.warning("余额数据缺少可用余额字段", asset=asset, keys=list(item.keys()))
                continue
            available = Decimal(str(available_raw))
            if available > 0:
                balance[asset] = available

        return balance
    
    async def get_account_info(self) -> Dict[str, Any]:
        """
        获取账户信息（包含总保证金余额）
        
        PM账户API返回字段：
        - totalAvailableBalance: 总可用余额
        - accountEquity: 账户权益
        - uniMMR: 统一保证金维持率
        
        Returns:
            账户信息字典，包含 totalMarginBalance, totalUnrealizedProfit 等
        """
        if self.use_unified_account:
            endpoint = "/papi/v1/account"
        else:
            endpoint = "/fapi/v3/account"
        
        data = await self._request("GET", endpoint, signed=True)
        if not isinstance(data, dict):
            raise ValueError("账户信息响应必须为对象")
        required = (("totalAvailableBalance", "accountEquity") if self.use_unified_account
                    else ("totalMarginBalance", "totalUnrealizedProfit", "totalWalletBalance", "availableBalance"))
        balances = {}
        for key in required:
            try:
                value = Decimal(str(data[key]))
            except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"账户信息缺少有效数值字段: {key}") from exc
            if not value.is_finite():
                raise ValueError(f"账户信息字段不是有限数值: {key}")
            balances[key] = value

        if self.use_unified_account:
            total_available = balances['totalAvailableBalance']
            account_equity = balances['accountEquity']
            
            logger.info(
                "PM账户API返回数据",
                endpoint=endpoint,
                totalAvailableBalance=total_available,
                accountEquity=account_equity,
                uniMMR=data.get('uniMMR'),
                accountStatus=data.get('accountStatus'),
                data_keys=list(data.keys())
            )
            
            return {
                'totalMarginBalance': account_equity,
                'totalUnrealizedProfit': Decimal(0),
                'totalWalletBalance': account_equity,
                'availableBalance': total_available,
                'accountStatus': data.get('accountStatus'),
                'assets': [],
                'positions': []
            }
        else:
            return {**data, **balances}
    
    async def get_ticker_price(self, symbol: str) -> Decimal:
        """
        获取交易对当前价格
        
        公共数据使用 fapi 端点（不需要签名）
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        data = await self._request("GET", "/fapi/v1/ticker/price", {"symbol": symbol}, signed=False)
        
        if not isinstance(data, dict) or 'price' not in data:
            raise ValueError(f"响应数据格式错误: {data}")
        
        return Decimal(str(data['price']))
    
    async def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict]:
        """
        获取当前挂单
        """
        params = {}
        if symbol:
            params["symbol"] = symbol.strip().upper()
        
        endpoint = "/papi/v1/um/openOrders" if self.use_unified_account else "/fapi/v1/openOrders"
        data = await self._request("GET", endpoint, params, signed=True)
        
        if not isinstance(data, list):
            raise ValueError(f"响应数据格式错误: 期望列表，实际为 {type(data).__name__}")
        
        return data
    
    async def get_order(self, symbol: str, order_id: int) -> Optional[Dict]:
        """
        查询单个订单状态
        
        Args:
            symbol: 交易对名称
            order_id: 订单ID
        
        Returns:
            订单详情字典，包含 symbol, orderId, status, executedQty, origQty 等字段
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        if not order_id:
            raise ValueError("必须提供 orderId")
        
        params = {
            "symbol": symbol.strip().upper(),
            "orderId": order_id
        }
        
        endpoint = "/papi/v1/um/order" if self.use_unified_account else "/fapi/v1/order"
        return await self._request("GET", endpoint, params, signed=True)

    async def get_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> Optional[Dict]:
        """按客户端订单号查询订单状态（R02-F3）

        写请求“结果未知”（超时/断连）后，先按 newClientOrderId 查询该订单是否已被
        交易所受理，避免盲目重发造成重复下单。

        Args:
            symbol: 交易对名称
            client_order_id: 客户端订单号（newClientOrderId）

        Returns:
            订单详情字典；订单不存在（-2011/-2013，含 PM 账户首查可见延迟）返回 None；
            其他错误原样抛出。
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        if not client_order_id or not str(client_order_id).strip():
            raise ValueError("客户端订单ID不能为空")

        params = {
            "symbol": symbol.strip().upper(),
            "origClientOrderId": str(client_order_id).strip(),
        }
        endpoint = "/papi/v1/um/order" if self.use_unified_account else "/fapi/v1/order"
        try:
            return await self._request("GET", endpoint, params, signed=True)
        except BinanceAPIError as e:
            # -2013 订单不存在（含可见延迟）、-2011 订单已不存在 → 视为“未查到”
            if e.code in (-2011, -2013):
                return None
            raise

    async def get_open_algo_orders(self, symbol: Optional[str] = None) -> List[Dict]:
        """读取交易所真实在挂条件单；旧 conditional 端点已被 algo 端点替代。"""
        params = {"algoType": "CONDITIONAL"}
        if symbol:
            params["symbol"] = symbol.strip().upper()
        endpoint = "/papi/v1/um/algo/openAlgoOrders" if self.use_unified_account else "/fapi/v1/openAlgoOrders"
        data = await self._request("GET", endpoint, params, signed=True)
        if not isinstance(data, list):
            raise ValueError(f"响应数据格式错误: 期望列表，实际为 {type(data).__name__}")
        return data

    async def get_algo_order(
        self, algo_id: Optional[int] = None, *, client_algo_id: Optional[str] = None,
    ) -> Dict:
        """查询条件单及触发后生成的实际订单号 actualOrderId。

        A triggered STOP is not evidence of a fill; callers must separately verify
        the ordinary order and userTrades before treating it as an exit.
        """
        if (algo_id is None) == (client_algo_id is None):
            raise ValueError("必须且只能提供 algoId 或 clientAlgoId")
        if algo_id is not None and (
            isinstance(algo_id, bool) or not isinstance(algo_id, int) or algo_id <= 0
        ):
            raise ValueError("algoId 必须为正整数")
        if client_algo_id is not None and (
            not isinstance(client_algo_id, str) or not client_algo_id.strip()
        ):
            raise ValueError("clientAlgoId 必须为非空字符串")
        params = ({"algoId": algo_id} if algo_id is not None
                  else {"clientAlgoId": client_algo_id})
        endpoint = "/papi/v1/um/algo/algoOrder" if self.use_unified_account else "/fapi/v1/algoOrder"
        data = await self._request("GET", endpoint, params, signed=True)
        expected_key = "algoId" if algo_id is not None else "clientAlgoId"
        expected_value = algo_id if algo_id is not None else client_algo_id
        if not isinstance(data, dict) or str(data.get(expected_key)) != str(expected_value):
            raise ValueError(f"{expected_key} 查询响应身份不匹配")
        return data
    
    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: Optional[Decimal] = None,
        price: Optional[Decimal] = None,
        order_type: str = "MARKET",
        *,
        client_order_id: Optional[str] = None,
        **kwargs
    ) -> Dict:
        """
        下单（自动调整精度）

        Args:
            symbol: 交易对名称
            side: 买卖方向 (BUY/SELL)
            quantity: 数量（自动调整到stepSize的整数倍）
            price: 价格（自动调整到tickSize的整数倍）
            order_type: 订单类型 (MARKET/LIMIT/STOP/STOP_MARKET/TAKE_PROFIT/TAKE_PROFIT_MARKET)
            client_order_id: 幂等标识 newClientOrderId（R02-F2）。同一交易意图内应复用
                同一个 ID；不传则在本次调用内生成一次并全程复用（重试复用同一 ID）。
            **kwargs: 其他参数（reduce_only / closePosition / timeInForce 等）

        Returns:
            订单响应字典（保留 orderId 等既有字段，向后兼容 R02-F4）
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        if side not in ["BUY", "SELL"]:
            raise ValueError(f"无效的订单方向: {side}")

        if order_type in _CONDITIONAL_TYPES:
            if order_type == "TRAILING_STOP_MARKET":
                trigger = kwargs.pop("activatePrice", None)
            else:
                trigger = kwargs.pop("triggerPrice", kwargs.pop("stopPrice", None))
            return await self.place_conditional_order(
                symbol, side, trigger, quantity, price, order_type,
                working_type=kwargs.pop("workingType", "CONTRACT_PRICE"),
                client_order_id=client_order_id, **kwargs,
            )
        
        close_position = str(kwargs.get("closePosition", "")).lower() == "true"

        if close_position and not self.use_unified_account:
            raise LocalOrderValidationError("普通订单平仓须指定 quantity 和 reduceOnly")
        
        if not close_position and quantity is None:
            raise ValueError("非平仓单必须提供数量")
        
        if not close_position and quantity is not None and quantity <= 0:
            raise ValueError(f"数量必须大于0: {quantity}")
        
        if order_type not in ("MARKET", "LIMIT"):
            raise ValueError(f"无效的订单类型: {order_type}")
        
        if order_type == "LIMIT" and price is None:
            raise ValueError("限价单必须提供价格")
        
        if price is not None and price <= 0:
            raise ValueError(f"价格必须大于0: {price}")

        # R02-F2：稳定幂等标识 —— 显式入参或 kwargs 中的 newClientOrderId 优先，否则本次调用内生成一次
        client_order_id = client_order_id or kwargs.pop("newClientOrderId", None)
        if not client_order_id:
            client_order_id = self._generate_client_order_id()
        
        # 检测市价单并记录警告（不拒绝执行，仅提醒）
        if order_type == 'MARKET':
            logger.warning(
                "检测到市价单，建议使用限价单以节省手续费",
                symbol=symbol,
                side=side,
                order_type=order_type,
                quantity=str(quantity) if quantity else None,
            )
        
        # 获取交易对精度信息
        precision_info = await self.get_symbol_info(symbol)
        step_size = precision_info.get('stepSize', '0.001')
        tick_size = precision_info.get('tickSize', Decimal('0.01'))
        
        # 自动调整数量精度
        adjusted_quantity = None
        if quantity is not None:
            adjusted_quantity = self._adjust_quantity_precision(quantity, step_size)
            logger.debug(
                f"{symbol} 数量精度调整",
                original_quantity=float(quantity),
                adjusted_quantity=float(adjusted_quantity),
                step_size=step_size
            )
        
        # 自动调整价格精度
        adjusted_price = None
        if price is not None:
            adjusted_price = self._adjust_price_precision(price, tick_size)
            logger.debug(
                f"{symbol} 价格精度调整",
                original_price=float(price),
                adjusted_price=float(adjusted_price),
                tick_size=float(tick_size)
            )
        
        params = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "newClientOrderId": client_order_id,
        }
        
        if order_type == "LIMIT":
            params["price"] = str(adjusted_price)
            params["timeInForce"] = kwargs.get("timeInForce", "GTC")
        
        reduce_only = str(kwargs.pop("reduce_only", kwargs.pop("reduceOnly", False))).lower() == "true"
        if reduce_only and kwargs.get("positionSide", "BOTH") != "BOTH":
            raise LocalOrderValidationError("双向持仓不能发送 reduceOnly")
        for key, value in kwargs.items():
            if key not in params and key != "closePosition":
                params[key] = str(value)

        # 平仓单需要显式传递 closePosition 参数
        # closePosition=true 时不需要 quantity，Binance 自动平全仓
        if close_position:
            params["closePosition"] = "true"
        elif adjusted_quantity is not None:
            params["quantity"] = str(adjusted_quantity)

        # reduce-only 订单
        if reduce_only:
            params["reduceOnly"] = "true"

        endpoint = "/papi/v1/um/order" if self.use_unified_account else "/fapi/v1/order"
        result = await self._request("POST", endpoint, params, idempotency_key=client_order_id)

        # 自动记录交易到统一交易记录表（失败不影响正常流程）
        if self.trade_logger:
            try:
                await self.trade_logger.log_order(
                    result,
                    symbol,
                    side,
                    order_type
                )
            except Exception as e:
                logger.warning("交易记录失败", error=str(e))

        return result

    async def place_conditional_order(
        self,
        symbol: str,
        side: str,
        stop_price: Optional[Decimal] = None,
        quantity: Optional[Decimal] = None,
        price: Optional[Decimal] = None,
        order_type: str = "STOP_MARKET",
        working_type: str = "CONTRACT_PRICE",
        *,
        client_order_id: Optional[str] = None,
        **kwargs
    ) -> Dict:
        """
        条件单下单（止盈止损单，自动调整精度）
        
        统一账户使用 /papi/v1/um/algo/order 端点，
        普通合约账户使用 /fapi/v1/algoOrder 端点。
        
        Args:
            symbol: 交易对名称
            side: 买卖方向 (BUY/SELL)
            stop_price: 触发价格（自动调整到tickSize的整数倍）
            quantity: 数量（自动调整到stepSize的整数倍）
            price: 限价（自动调整到tickSize的整数倍，仅 STOP/TAKE_PROFIT 类型需要）
            order_type: 条件单类型
                - STOP_MARKET: 止损市价单（默认）
                - STOP: 止损限价单
                - TAKE_PROFIT_MARKET: 止盈市价单
                - TAKE_PROFIT: 止盈限价单
                - TRAILING_STOP_MARKET: 追踪止损市价单
            working_type: 触发价格类型
                - CONTRACT_PRICE: 合约价格（默认）
                - MARK_PRICE: 标记价格
        
        Returns:
            订单响应字典
        """
        # 参数验证
        if not symbol or not symbol.strip():
            raise LocalOrderValidationError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        if side not in ["BUY", "SELL"]:
            raise LocalOrderValidationError(f"无效的订单方向: {side}")
        
        if order_type not in _CONDITIONAL_TYPES:
            raise LocalOrderValidationError(f"无效的条件单类型: {order_type}")
        
        if working_type not in ["CONTRACT_PRICE", "MARK_PRICE"]:
            raise LocalOrderValidationError(f"无效的触发价格类型: {working_type}，有效类型: CONTRACT_PRICE, MARK_PRICE")
        
        trailing = order_type == "TRAILING_STOP_MARKET"
        if trailing:
            stop_price = kwargs.pop("activatePrice", stop_price)
            try:
                rate = Decimal(str(kwargs.get("callbackRate")))
                if not rate.is_finite() or not Decimal("0.1") <= rate <= 20:
                    raise InvalidOperation()
            except InvalidOperation as exc:
                raise LocalOrderValidationError("追踪止损必须提供有效 callbackRate") from exc
        if stop_price is not None:
            stop_price = Decimal(str(stop_price))
        if (not trailing and stop_price is None) or (stop_price is not None and stop_price <= 0):
            raise LocalOrderValidationError(f"触发价格必须大于0: {stop_price}")
        
        # 限价类型需要提供价格
        if order_type in ("STOP", "TAKE_PROFIT") and price is None:
            raise LocalOrderValidationError(f"{order_type} 类型必须提供限价 price")
        
        # 检查是否平仓单
        close_position = str(kwargs.get("closePosition", "")).lower() == "true"
        reduce_only = str(kwargs.pop("reduce_only", kwargs.pop("reduceOnly", False))).lower() == "true"
        if not self.use_unified_account:
            if close_position and (order_type not in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
                                   or quantity is not None or reduce_only):
                raise LocalOrderValidationError("closePosition 仅适用于不带 quantity 和 reduceOnly 的市价止盈止损单")
            position_side = kwargs.get("positionSide", "BOTH")
            if reduce_only and position_side != "BOTH":
                raise LocalOrderValidationError("双向持仓不能发送 reduceOnly")
            if close_position and (side, position_side) in (("BUY", "LONG"), ("SELL", "SHORT")):
                raise LocalOrderValidationError("closePosition 方向与持仓不符")
        
        if not close_position and quantity is None:
            raise LocalOrderValidationError("非平仓条件单必须提供数量")
        
        if not close_position and quantity is not None and quantity <= 0:
            raise LocalOrderValidationError(f"数量必须大于0: {quantity}")
        
        # 市价条件单（STOP_MARKET/TAKE_PROFIT_MARKET/TRAILING_STOP_MARKET）不需要限价 price，
        # 跳过 price > 0 验证；仅限价条件单（STOP/TAKE_PROFIT）需要有效 price
        if order_type in ("STOP", "TAKE_PROFIT") and price is not None and price <= 0:
            raise LocalOrderValidationError(f"限价条件单价格必须大于0: {price}")
        
        # 获取交易对精度信息
        try:
            precision_info = await self.get_symbol_info(symbol)
        except Exception as exc:
            raise PreSubmissionError("conditional order symbol lookup failed before POST") from exc
        step_size = precision_info.get('stepSize', '0.001')
        tick_size = precision_info.get('tickSize', Decimal('0.01'))
        
        # 自动调整触发价格精度
        try:
            adjusted_stop_price = self._adjust_price_precision(stop_price, tick_size) if stop_price is not None else None
        except Exception as exc:
            raise PreSubmissionError("conditional order stop precision failed before POST") from exc

        # 价格合理性校验：防止 stop_price 距离当前价格太近导致 -2021 错误 ⭐
        # 场景：止损单已触发但限价未成交，重新补单时当前价格已越过 stop_price
        if order_type in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"):
            try:
                ticker = await self.get_ticker(symbol)
                current_price = Decimal(str(ticker.get("lastPrice", "0")))
                if current_price > 0:
                    # 最小安全距离：至少 5 个 tick_size 或 0.1%，取较大值
                    min_safe_distance = max(tick_size * 5, current_price * Decimal("0.001"))
                    adjusted_stop_price = self._validate_stop_price(
                        adjusted_stop_price, current_price, side, order_type, min_safe_distance, tick_size, symbol
                    )
            except Exception as e:
                logger.warning("价格校验失败，跳过（不影响订单执行）", symbol=symbol, error=str(e))

        logger.debug(
            f"{symbol} 触发价格精度调整",
            original_stop_price=stop_price,
            adjusted_stop_price=adjusted_stop_price,
            tick_size=float(tick_size)
        )
        
        # 检测市价条件单并记录警告（不拒绝执行，仅提醒）
        if order_type in ('STOP_MARKET', 'TAKE_PROFIT_MARKET'):
            logger.warning(
                "检测到市价条件单，建议使用限价条件单（STOP/TAKE_PROFIT）",
                symbol=symbol,
                side=side,
                order_type=order_type,
                stop_price=str(adjusted_stop_price),
            )
        
        # 自动调整数量精度
        adjusted_quantity = None
        if quantity is not None:
            try:
                adjusted_quantity = self._adjust_quantity_precision(quantity, step_size)
            except Exception as exc:
                raise PreSubmissionError("conditional order quantity precision failed before POST") from exc
            logger.debug(
                f"{symbol} 数量精度调整",
                original_quantity=float(quantity),
                adjusted_quantity=float(adjusted_quantity),
                step_size=step_size
            )
        
        # 自动调整限价精度
        adjusted_price = None
        if price is not None:
            try:
                adjusted_price = self._adjust_price_precision(price, tick_size)
            except Exception as exc:
                raise PreSubmissionError("conditional order limit precision failed before POST") from exc
            logger.debug(
                f"{symbol} 限价精度调整",
                original_price=float(price),
                adjusted_price=float(adjusted_price),
                tick_size=float(tick_size)
            )
        
        params = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "workingType": working_type,
        }

        identifiers = [
            value for value in (client_order_id, kwargs.pop("clientAlgoId", None),
                                kwargs.pop("newClientOrderId", None)) if value is not None
        ]
        if len(set(identifiers)) > 1:
            raise LocalOrderValidationError("条件单客户端标识冲突")
        algo_client_id = identifiers[0] if identifiers else self._generate_client_order_id()
        params.update(algoType="CONDITIONAL", clientAlgoId=algo_client_id)
        if adjusted_stop_price is not None:
            params["activatePrice" if trailing else "triggerPrice"] = str(adjusted_stop_price)
        if close_position:
            params["closePosition"] = "true"
        else:
            params["quantity"] = str(adjusted_quantity)

        if order_type in ("STOP", "TAKE_PROFIT"):
            params["price"] = str(adjusted_price)
            params["timeInForce"] = kwargs.get("timeInForce", "GTC")
        if reduce_only:
            params["reduceOnly"] = "true"
        for key, value in kwargs.items():
            if key not in params and key != "closePosition":
                params[key] = str(value)

        endpoint = "/papi/v1/um/algo/order" if self.use_unified_account else "/fapi/v1/algoOrder"
        if not self.use_unified_account and self.trade_logger:
            return await self._post_owned_classic_algo(params)
        result = await self._request("POST", endpoint, params, idempotency_key=algo_client_id)

        # 自动记录条件单交易到统一交易记录表（失败不影响正常流程）
        if self.trade_logger:
            try:
                await self.trade_logger.log_order(
                    result,
                    symbol,
                    side,
                    order_type
                )
            except Exception as e:
                logger.warning("条件单交易记录失败", error=str(e))

        return result

    async def _post_owned_classic_algo(self, params):
        """Retain the original client ID across strategy retries and process restarts."""
        journal = ClassicAlgoIntents()
        endpoint = "/fapi/v1/algoOrder"
        symbol = params["symbol"]
        account, strategy = self.trade_logger.account_id, self.trade_logger.strategy_name
        client_id = params["clientAlgoId"]
        try:
            existing = journal.claim(account, strategy, params)
        except Exception as exc:
            raise PreSubmissionError("无法持久化经典条件单意图，暂停提交") from exc
        if existing:
            raise UnknownOrderResultError("POST", endpoint, symbol=symbol, client_order_id=existing,
                                          original_error=ValueError("同类保护单仍待核对原始客户端标识"))
        try:
            result = await self._request("POST", endpoint, params, idempotency_key=client_id)
        except BinanceAPIError as exc:
            # Only definite parameter, balance and trigger rejections permit a new intent.
            if _coerce_rate_limit_code(exc.code) in (-1013, -1021, -1022, -1100, -1102, -1111, -2019, -2021, -2022, -4136, -4507):
                journal.resolve(account, strategy, symbol, client_id)
                raise
            raise UnknownOrderResultError("POST", endpoint, symbol=symbol, client_order_id=client_id,
                                          original_error=exc) from exc
        try:
            if (result.get("clientAlgoId") != client_id or result.get("symbol") != symbol
                    or result.get("side") != params["side"] or result.get("orderType") != params["type"]
                    or not str(result.get("algoId", "")).isdigit() or int(result["algoId"]) <= 0):
                raise ValueError("经典 Algo 回执与持久化委托参数不匹配")
            logged = await self.trade_logger.log_order(result, symbol, params["side"], params["type"])
            if logged is not True or result.get("algoStatus") != "NEW":
                raise ValueError("须核对条件单状态及策略归属回执")
            journal.resolve(account, strategy, symbol, client_id)
        except Exception as exc:
            raise UnknownOrderResultError("POST", endpoint, symbol=symbol, client_order_id=client_id,
                                          original_error=exc) from exc
        return result

    def _validate_stop_price(
        self,
        stop_price: Decimal,
        current_price: Decimal,
        side: str,
        order_type: str,
        min_safe_distance: Decimal,
        tick_size: Decimal,
        symbol: str,
    ) -> Decimal:
        """
        校验并调整 stop_price，防止因距离当前价格太近导致 -2021 错误
        
        Binance 规则：
        - STOP BUY (short 止损): stop_price > current_price，否则立即触发
        - STOP SELL (long 止损): stop_price < current_price，否则立即触发
        - TAKE_PROFIT BUY (short 止盈): stop_price < current_price，否则立即触发
        - TAKE_PROFIT SELL (long 止盈): stop_price > current_price，否则立即触发
        
        Args:
            stop_price: 原始触发价
            current_price: 当前最新价
            side: BUY/SELL
            order_type: STOP/STOP_MARKET/TAKE_PROFIT/TAKE_PROFIT_MARKET
            min_safe_distance: 最小安全距离
            tick_size: 价格精度
            symbol: 交易对（仅用于日志）
        
        Returns:
            调整后的触发价
        """
        is_stop = order_type in ("STOP", "STOP_MARKET")
        adjusted = stop_price

        if is_stop:
            # STOP 订单：BUY = 做空止损, SELL = 做多止损
            if side == "BUY" and stop_price <= current_price:
                # 做空止损价低于当前价 → 调整为当前价 + 安全距离
                adjusted = current_price + min_safe_distance
                logger.warning(
                    "做空止损价低于当前价，自动调整",
                    symbol=symbol,
                    original=float(stop_price),
                    adjusted=float(adjusted),
                    current_price=float(current_price),
                )
            elif side == "SELL" and stop_price >= current_price:
                # 做多止损价高于当前价 → 调整为当前价 - 安全距离
                adjusted = current_price - min_safe_distance
                logger.warning(
                    "做多止损价高于当前价，自动调整",
                    symbol=symbol,
                    original=float(stop_price),
                    adjusted=float(adjusted),
                    current_price=float(current_price),
                )
        else:
            # TAKE_PROFIT 订单：BUY = 做空止盈, SELL = 做多止盈
            if side == "BUY" and stop_price >= current_price:
                # 做空止盈价高于当前价 → 调整为当前价 - 安全距离
                adjusted = current_price - min_safe_distance
                logger.warning(
                    "做空止盈价高于当前价，自动调整",
                    symbol=symbol,
                    original=float(stop_price),
                    adjusted=float(adjusted),
                    current_price=float(current_price),
                )
            elif side == "SELL" and stop_price <= current_price:
                # 做多止盈价低于当前价 → 调整为当前价 + 安全距离
                adjusted = current_price + min_safe_distance
                logger.warning(
                    "做多止盈价低于当前价，自动调整",
                    symbol=symbol,
                    original=float(stop_price),
                    adjusted=float(adjusted),
                    current_price=float(current_price),
                )

        # 确保调整后的价格至少为 1 个 tick_size
        if adjusted <= 0:
            adjusted = tick_size

        return self._adjust_price_precision(adjusted, tick_size)

    async def get_position(self, symbol: Optional[str] = None) -> List[Dict]:
        """查询持仓"""
        params = {}
        if symbol:
            params["symbol"] = symbol.strip().upper()
        
        endpoint = "/papi/v1/um/positionRisk" if self.use_unified_account else "/fapi/v2/positionRisk"
        data = await self._request("GET", endpoint, params)
        return _validate_position_risk(data, params.get("symbol"), not self.use_unified_account)

    async def get_um_account_positions(self) -> List[Dict]:
        """取账户快照中的全部仓位，独立于 positionRisk 核验。"""
        endpoint = "/papi/v2/um/account" if self.use_unified_account else "/fapi/v3/account"
        account = await self._request("GET", endpoint, {})
        if not isinstance(account, dict) or not isinstance(account.get("positions"), list):
            raise ValueError("UM account V2 positions response is incomplete")
        return _position_rows(account["positions"])
    
    async def cancel_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None
    ) -> Dict:
        """
        撤销订单

        撤单成功（HTTP 200）后，按响应 status + executedQty 判据决定是否同步标记
        trade_records 入场记录 NEW→CANCELED（方案 9.3.1）：
          - status=='CANCELED' AND executedQty==0 → 标记
          - status=='FILLED'（撤销瞬间成交）→ 不标记
          - executedQty>0（部分成交后撤）→ 不标记 + warning

        交易所返回 -2011（订单不存在/已消失）时，get_order 复查终态：
          - 复查仍为 CANCELED/EXPIRED → 标记
          - 复查为 FILLED/NEW/PARTIALLY_FILLED → 不标记
          - 复查失败 → 不标记仅告警（保守）

        其他 BinanceAPIError 原样抛出，不做标记处理。
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        if not order_id and not client_order_id:
            raise ValueError("必须提供 orderId 或 clientOrderId")

        if order_id is not None and not str(order_id).strip():
            raise ValueError("订单ID不能为空")

        if client_order_id is not None and not str(client_order_id).strip():
            raise ValueError("客户端订单ID不能为空")

        params = {"symbol": symbol.strip().upper()}

        if order_id:
            params["orderId"] = str(order_id).strip()
        elif client_order_id:
            params["origClientOrderId"] = str(client_order_id).strip()

        endpoint = "/papi/v1/um/order" if self.use_unified_account else "/fapi/v1/order"

        try:
            result = await self._request("DELETE", endpoint, params)
        except BinanceAPIError as e:
            # -2011：订单不存在/已消失——get_order 复查终态后再决定标记
            if e.code == -2011 and order_id:
                await self._mark_entry_after_cancel_missing(symbol, str(order_id))
            raise

        # 撤单响应判据决定是否标记
        await self._mark_entry_by_cancel_response(result, symbol, str(order_id) if order_id else None)
        return result

    async def _mark_entry_by_cancel_response(self, result: Dict, symbol: str, order_id: Optional[str]) -> None:
        """按撤单响应 status + executedQty 判据标记 trade_records NEW→CANCELED

        判据（方案 9.3.1）：
          - status=='CANCELED' AND executedQty==0 → 标记
          - status=='FILLED' → 不标记（撤销瞬间成交，已是真实持仓）
          - executedQty>0 → 不标记 + warning（部分成交后撤，残余仓位需要互斥继续拦截）
          - 其他 status → 不标记，仅告警（未知状态保守不碰）

        本函数为内部 helper，不抛出任何异常——标记失败仅告警，绝不影响撤单主流程。
        """
        if not self.trade_logger or not order_id:
            return
        try:
            if (result.get("symbol", symbol.strip().upper()) != symbol.strip().upper()
                or str(result.get("orderId", order_id)) != str(order_id)):
                return
            status = result.get("status", "")
            # F5 加固：若响应缺 executedQty 键（某些交易所实现），且 status==CANCELED，
            # 无法区分"真 0 成交"和"键缺失"——保守不标记并告警。否则部分成交记录
            # 会被误标 CANCELED，其真实持仓退出互斥 → 跨策略双开（资金风险）。
            if "executedQty" not in result:
                logger.warning(
                    "撤单响应缺 executedQty 键，保守跳过入场记录标记",
                    symbol=symbol, order_id=order_id, status=status,
                )
                return
            executed_qty = Decimal(str(result["executedQty"]))
            if not executed_qty.is_finite() or executed_qty < 0:
                return
            if status in ("CANCELED", "EXPIRED") and executed_qty == 0:
                await self.trade_logger.mark_entry_canceled(order_id, symbol)
            elif status == "FILLED":
                logger.info(
                    "撤单响应 FILLED，跳过入场记录标记（撤销瞬间成交）",
                    symbol=symbol, order_id=order_id,
                )
            elif executed_qty > 0:
                logger.warning(
                    "撤单响应 executedQty>0，跳过入场记录标记（部分成交后撤）",
                    symbol=symbol, order_id=order_id, executedQty=executed_qty,
                )
            else:
                logger.warning(
                    "撤单响应异常状态，跳过入场记录标记",
                    symbol=symbol, order_id=order_id, status=status,
                )
        except Exception as e:
            logger.warning(
                "撤单终态标记分支异常，不影响撤单主流程",
                symbol=symbol, order_id=order_id, error=str(e)[:200],
            )

    async def _mark_entry_after_cancel_missing(self, symbol: str, order_id: str) -> None:
        """cancel 返回 -2011 时 get_order 复查终态并决定标记

        本函数为内部 helper，仅在 cancel_order 捕获 -2011 后调用。get_order 失败或
        返回非终态时保守不标记，绝不抛异常影响上层。
        """
        if not self.trade_logger:
            return
        try:
            order_int = int(order_id)
        except (ValueError, TypeError):
            logger.warning("撤单 -2011 后 order_id 非整数，无法 get_order 复查", symbol=symbol, order_id=order_id)
            return
        try:
            order = await self.get_order(symbol, order_int)
        except Exception as e:
            logger.warning(
                "撤单 -2011 后 get_order 复查仍失败，跳过标记",
                symbol=symbol, order_id=order_id, error=str(e)[:200],
            )
            return
        if not order:
            return
        status = order.get("status", "")
        if status in ("CANCELED", "EXPIRED"):
            # 即便已撤销，部分成交仍属于该策略。核对该交易对及委托自身的零成交回执。
            if str(order.get("orderId")) != str(order_id) or order.get("symbol") != symbol.strip().upper():
                return
            try:
                quantity = Decimal(str(order["executedQty"]))
            except (KeyError, ArithmeticError, ValueError):
                return
            if quantity.is_finite() and quantity == 0:
                await self.trade_logger.mark_entry_canceled(order_id, symbol)
        elif status in ("FILLED", "NEW", "PARTIALLY_FILLED"):
            logger.info(
                "撤单 -2011 后 get_order 显示未取消，跳过标记",
                symbol=symbol, order_id=order_id, status=status,
            )
        else:
            logger.info(
                "撤单 -2011 后 get_order 状态非终态，跳过标记",
                symbol=symbol, order_id=order_id, status=status,
            )
    
    async def cancel_algo_order(
        self,
        symbol: str,
        algo_id: int
    ) -> Dict:
        """按交易所 Algo ID 撤销单笔条件单。"""
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        if not algo_id or algo_id <= 0:
            raise ValueError(f"无效的条件单ID: {algo_id}")
        
        params = {
            "symbol": symbol.strip().upper(),
            "algoId": algo_id
        }
        
        endpoint = "/papi/v1/um/algo/order"
        if self.trade_logger is not None or not self.use_unified_account:
            order = await self.get_algo_order(algo_id)
            if order.get("symbol") != params["symbol"] or str(order.get("algoId")) != str(algo_id):
                raise ValueError("撤单 Algo ID 或交易对不符")
            if self.trade_logger is not None:
                from .condition_orders import strategy_owned_algos
                if not await strategy_owned_algos(self, symbol=params["symbol"], orders=[order]):
                    raise ValueError("不能撤销其他策略的条件单")
        if not self.use_unified_account:
            endpoint = "/fapi/v1/algoOrder"
        result = await self._request("DELETE", endpoint, {"algoId": algo_id})
        if self.trade_logger is not None:
            confirmed = (result.get("complete") is True if self.use_unified_account else
                         str(result.get("code")) == "200" and str(result.get("algoId")) == str(algo_id))
            if not confirmed:
                raise ValueError("撤单回执缺少已确认的 Algo ID")
            from .condition_orders import mark_owned_algo
            await mark_owned_algo(self, symbol.strip().upper(), algo_id, "CANCELED")
        return result
    
    async def cancel_all_algo_orders(
        self,
        symbol: str
    ) -> Dict:
        """撤销指定交易对的全部条件单。"""
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        if self.trade_logger is not None:
            from .condition_orders import cancel_strategy_algos
            return await cancel_strategy_algos(self, symbol.strip().upper())
        params = {"symbol": symbol.strip().upper()}
        endpoint = "/papi/v1/um/algo/allOpenOrders" if self.use_unified_account else "/fapi/v1/algoOpenOrders"
        return await self._request("DELETE", endpoint, params)
    
    async def get_klines(
        self,
        symbol: str,
        interval: str = "1h",
        limit: int = 500
    ) -> List[Dict]:
        """
        获取K线数据
        
        公共数据使用 fapi 端点（不需要签名）
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        params = {
            "symbol": symbol,
            "interval": interval,
            "limit": limit
        }
        
        data = await self._request("GET", "/fapi/v1/klines", params, signed=False)
        
        if not isinstance(data, list):
            raise ValueError(f"响应数据格式错误: 期望列表，实际为 {type(data).__name__}")
        
        klines = []
        for kline in data:
            if len(kline) >= 12:
                klines.append({
                    'open_time': kline[0],
                    'open': Decimal(str(kline[1])),
                    'high': Decimal(str(kline[2])),
                    'low': Decimal(str(kline[3])),
                    'close': Decimal(str(kline[4])),
                    'volume': Decimal(str(kline[5])),
                    'close_time': kline[6],
                    'quote_volume': Decimal(str(kline[7])),
                    'trades': kline[8],
                    'taker_buy_base': Decimal(str(kline[9])),
                    'taker_buy_quote': Decimal(str(kline[10])),
                })
        
        return klines
    
    async def set_leverage(self, symbol: str, leverage: int) -> Dict:
        """
        设置杠杆倍数
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        if leverage < 1 or leverage > 125:
            raise ValueError(f"杠杆倍数必须在1-125之间: {leverage}")
        
        params = {
            "symbol": symbol.strip().upper(),
            "leverage": leverage
        }
        
        endpoint = "/papi/v1/um/leverage" if self.use_unified_account else "/fapi/v1/leverage"
        # 设置杠杆为幂等写操作：失败重试不会产生副作用，保留既有重试语义
        return await self._request("POST", endpoint, params, idempotent=True)
    
    async def get_exchange_info(self) -> Dict[str, Any]:
        """
        获取交易所信息
        
        公共数据使用 fapi 端点（不需要签名）
        
        Returns:
            交易所信息字典，包含交易对列表、服务器时间等
        """
        data = await self._request("GET", "/fapi/v1/exchangeInfo", signed=False)
        
        if not isinstance(data, dict):
            raise ValueError(f"响应数据格式错误: 期望字典，实际为 {type(data).__name__}")
        
        return data
    
    async def get_symbol_info(self, symbol: str) -> Dict[str, Any]:
        """
        获取交易对精度信息（带缓存）
        
        Args:
            symbol: 交易对名称
        
        Returns:
            包含 quantityPrecision, pricePrecision, stepSize, tickSize 等字段的字典
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        # 检查缓存
        if symbol in self._symbol_precision_cache:
            return self._symbol_precision_cache[symbol]
        
        exchange_info = await self.get_exchange_info()
        
        for s in exchange_info.get('symbols', []):
            if s.get('symbol') == symbol:
                filters = {}
                for f in s.get('filters', []):
                    if f['filterType'] == 'LOT_SIZE':
                        step_size = f.get('stepSize')
                        if step_size is None:
                            raise ValueError(f"{symbol} LOT_SIZE 缺少 stepSize")
                        filters['stepSize'] = step_size  # v6.16.6：保存原始stepSize供精度截断
                        min_qty = f.get('minQty')
                        if min_qty is not None:
                            filters['minQty'] = min_qty
                        if '.' in step_size:
                            filters['quantityPrecision'] = len(step_size.split('.')[1].rstrip('0') or '0')
                        else:
                            filters['quantityPrecision'] = 0
                    elif f['filterType'] == 'PRICE_FILTER':
                        tick_size = f.get('tickSize')
                        if tick_size is None:
                            raise ValueError(f"{symbol} PRICE_FILTER 缺少 tickSize")
                        filters['tickSize'] = Decimal(tick_size)
                        if '.' in tick_size:
                            filters['pricePrecision'] = len(tick_size.split('.')[1].rstrip('0') or '0')
                        else:
                            filters['pricePrecision'] = 0
                    elif f['filterType'] == 'MIN_NOTIONAL':
                        notional = f.get('notional')
                        if notional is not None:
                            filters['minNotional'] = notional
                
                if not filters.get('stepSize') or not filters.get('tickSize'):
                    raise ValueError(
                        f"{symbol} 交易所精度信息缺少 LOT_SIZE 或 PRICE_FILTER"
                    )
                step = Decimal(str(filters['stepSize']))
                tick = filters['tickSize']
                if not step.is_finite() or not tick.is_finite() or step <= 0 or tick <= 0:
                    raise ValueError(f"{symbol} 交易所精度信息步长无效")

                # 仅缓存完整、有效的交易所精度信息
                self._symbol_precision_cache[symbol] = filters
                logger.info(
                    f"{symbol} 精度信息已缓存",
                    quantity_precision=filters.get('quantityPrecision'),
                    price_precision=filters.get('pricePrecision'),
                    step_size=filters.get('stepSize'),
                    tick_size=filters.get('tickSize')
                )
                return filters
        
        raise ValueError(f"交易所信息中未找到交易对 {symbol}，停止使用猜测精度下单")
    
    def _adjust_quantity_precision(
        self,
        quantity: Decimal,
        step_size: str
    ) -> Decimal:
        """
        调整数量精度（向下取整到stepSize的整数倍）
        
        注意：数量必须向下取整，避免超出账户余额
        
        Args:
            quantity: 原始数量
            step_size: 步长（如 '0.001'）
        
        Returns:
            调整后的数量
        """
        if not step_size or step_size == '0':
            return quantity
        
        step = Decimal(step_size)
        # 向下取整到stepSize的整数倍
        adjusted = (quantity // step) * step
        
        return adjusted
    
    def _adjust_price_precision(
        self,
        price: Decimal,
        tick_size: Decimal
    ) -> Decimal:
        """
        调整价格精度（四舍五入到tickSize的整数倍）
        
        注意：价格应该四舍五入到最近的tickSize整数倍
        
        Args:
            price: 原始价格
            tick_size: 价格步长
        
        Returns:
            调整后的价格
        """
        if not tick_size or tick_size == 0:
            return price
        
        # 四舍五入到tickSize的整数倍
        # 使用 Decimal 的 quantize 方法进行精确的四舍五入
        # normalize() 去除 tick_size 尾随零（如 0.01000 → 0.01），避免结果精度错误
        normalized = tick_size.normalize()
        adjusted = (price / normalized).quantize(Decimal('1'), rounding='ROUND_HALF_UP') * normalized
        
        return adjusted
    
    async def get_orderbook(self, symbol: str, limit: int = 5) -> Dict[str, Any]:
        """
        获取订单簿深度
        
        公共数据使用 fapi 端点（不需要签名）
        
        Args:
            symbol: 交易对名称
            limit: 深度限制（默认5）
        
        Returns:
            包含 bids 和 asks 的字典，每个元素为 [price, quantity]
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        params = {
            "symbol": symbol,
            "limit": limit
        }
        
        data = await self._request("GET", "/fapi/v1/depth", params, signed=False)
        
        if not isinstance(data, dict) or 'bids' not in data or 'asks' not in data:
            raise ValueError(f"订单簿数据格式错误: {data}")
        
        return data
    
    async def get_funding_rate(self, symbol: str) -> float:
        """
        获取当前资金费率
        
        公共数据使用 fapi 端点（不需要签名）
        
        Args:
            symbol: 交易对名称
        
        Returns:
            资金费率（小数形式）
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        data = await self._request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol}, signed=False)
        
        if not isinstance(data, dict):
            raise ValueError(f"资金费率数据格式错误: {data}")
        
        last_funding_rate = float(data.get('lastFundingRate', 0))
        
        if last_funding_rate == 0:
            funding_rate_str = data.get('fundingRate', '0')
            last_funding_rate = float(funding_rate_str) if funding_rate_str else 0.0
        
        return last_funding_rate
    
    async def get_ticker(self, symbol: str) -> Dict[str, Any]:
        """
        获取24小时价格变动统计
        
        公共数据使用 fapi 端点（不需要签名）
        
        Args:
            symbol: 交易对名称
        
        Returns:
            包含 priceChangePercent, lastPrice, highPrice, lowPrice, volume 等字段的字典
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")
        
        symbol = symbol.strip().upper()
        
        data = await self._request("GET", "/fapi/v1/ticker/24hr", {"symbol": symbol}, signed=False)
        
        if not isinstance(data, dict):
            raise ValueError(f"24hr数据格式错误: {data}")
        
        return data
    
    async def get_income_history(
        self,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        income_type: str = "REALIZED_PNL",
        limit: int = 1000
    ) -> List[Dict]:
        """
        获取账户收入/支出流水

        用于日报统计胜率，查询指定时间范围内的已实现盈亏记录。

        Args:
            start_time: 起始时间戳（毫秒），默认当天00:00 UTC
            end_time: 结束时间戳（毫秒），默认当前时间
            income_type: 收入类型，默认 "REALIZED_PNL"
            limit: 最大返回条数（默认1000，最大1000）

        Returns:
            收入记录列表，每条包含 symbol, incomeType, income, time 等字段

        """
        params = {
            "incomeType": income_type,
            "limit": limit
        }

        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time

        endpoint = "/papi/v1/um/income" if self.use_unified_account else "/fapi/v1/income"
        data = await self._request("GET", endpoint, params, signed=True)

        if not isinstance(data, list):
            raise TypeError("income API 响应必须为列表")

        return data

    async def get_order_history(
        self,
        symbol: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 1000
    ) -> List[Dict]:
        """
        查询指定交易对的历史订单（含成交状态）

        用于周报统计本周实际成交笔数，解决 trade_records 只记录委托(NEW)
        而无法反映成交(FILLED)的数据断层问题。

        Args:
            symbol: 交易对（如 "BTCUSDT"）
            start_time: 起始时间戳（毫秒）
            end_time: 结束时间戳（毫秒）
            limit: 最大返回条数（默认1000，最大1000）

        Returns:
            订单列表，每条包含 symbol, orderId, status, avgPrice, executedQty 等
        """
        params = {
            "symbol": symbol.upper(),
            "limit": limit
        }

        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time

        endpoint = "/papi/v1/um/allOrders" if self.use_unified_account else "/fapi/v1/allOrders"
        data = await self._request("GET", endpoint, params, signed=True)
        if not isinstance(data, list):
            raise TypeError("allOrders API 响应必须为列表")

        return data

    async def get_user_trades(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: Optional[int] = None,
        from_id: Optional[int] = None,
    ) -> List[Dict]:
        """
        查询成交明细（userTrades）

        用于事后核对真实成交与手续费（佣金只在 userTrades 中返回，下单结果不含）。
        支持按指定订单号精准拉取该订单全部分笔成交，也支持按时间范围拉取某币种成交，
        并可通过 end_time / limit 组合实现分页。

        分页语义：仅当返回条数 < limit 时可判定到页尾；若恰好返回 limit 条，
        调用方需按 trade_time 递增缩小窗口继续拉取，或使用游标逐页递进。
        不传任何可选参数时，行为与本方法引入分页能力之前完全一致（向后兼容）。

        Args:
            symbol: 交易对（如 "BTCUSDT"）
            order_id: 订单ID（可选，提供时只返回该订单的成交明细）
            start_time: 起始时间戳（毫秒，可选）
            end_time: 结束时间戳（毫秒，可选；用于时间窗上界或分页边界）
            limit: 最大返回条数（可选，不传时由币安默认 500 条；上限 1000）
            from_id: 从指定 trade id 开始续传（可选，币安原生支持；用于同毫秒跨页）

        Returns:
            userTrades 成交明细列表，每条包含 id, orderId, commission,
            commissionAsset, symbol, qty 等字段
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        # PM UM userTrades 契约：fromId 与 startTime/endTime 互斥
        # 在 params 组装之前拦截，命中即抛，不进任何请求逻辑
        if from_id is not None and (start_time is not None or end_time is not None):
            raise ValueError(
                "from_id 与 start_time/end_time 互斥，不能同时传入"
                "（PM UM userTrades 契约约束）"
            )

        params: Dict[str, Any] = {"symbol": symbol.strip().upper()}
        if order_id is not None:
            params["orderId"] = order_id
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time
        if limit is not None:
            params["limit"] = limit
        if from_id is not None:
            params["fromId"] = from_id

        # PM 账户走 /papi/v1/um/userTrades，普通合约账户走 /fapi/v1/userTrades
        endpoint = (
            "/papi/v1/um/userTrades"
            if self.use_unified_account
            else "/fapi/v1/userTrades"
        )
        data = await self._request("GET", endpoint, params, signed=True)

        if not isinstance(data, list):
            raise TypeError("userTrades API 响应必须为列表")

        return data

    async def get_open_interest_hist(
        self,
        symbol: str,
        period: str = "5m",
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 100
    ) -> List[Dict]:
        """
        获取持仓量（OI）历史数据

        GET /futures/data/openInterestHist

        Args:
            symbol: 交易对
            period: 数据周期（5m/15m/30m/1h/2h/4h/6h/12h/1d）
            start_time: 起始时间戳（毫秒）
            end_time: 结束时间戳（毫秒）
            limit: 最大返回条数（默认100，最大500）

        Returns:
            OI历史数据列表，每条包含 symbol, sumOpenInterest, sumOpenInterestValue, timestamp
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        symbol = symbol.strip().upper()

        params = {
            "symbol": symbol,
            "period": period,
            "limit": min(limit, 500),
        }
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time

        data = await self._request("GET", "/futures/data/openInterestHist", params, signed=False)

        if not isinstance(data, list):
            return []

        return data

    async def get_funding_rate_history(
        self,
        symbol: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 100
    ) -> List[Dict]:
        """
        获取历史资金费率数据

        GET /fapi/v1/fundingRate

        用于获取指定时间戳对应的历史费率快照，实现 HRS 策略的
        "使用历史费率快照而非实时费率" 的要求。

        Args:
            symbol: 交易对
            start_time: 起始时间戳（毫秒）
            end_time: 结束时间戳（毫秒）
            limit: 最大返回条数（默认100，最大1000）

        Returns:
            历史费率列表，每条包含 symbol, fundingRate, fundingTime, markPrice
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        symbol = symbol.strip().upper()

        params = {
            "symbol": symbol,
            "limit": min(limit, 1000),
        }
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time

        data = await self._request("GET", "/fapi/v1/fundingRate", params, signed=False)

        if not isinstance(data, list):
            return []

        return data

    async def get_all_tickers(self) -> List[Dict]:
        """
        获取所有交易对的24小时价格变动统计

        GET /fapi/v1/ticker/24hr

        Returns:
            所有交易对的24hr统计列表
        """
        data = await self._request("GET", "/fapi/v1/ticker/24hr", signed=False)

        if not isinstance(data, list):
            return []

        return data

    async def get_open_interest(self, symbol: str) -> float:
        """
        获取当前持仓量（OI）

        GET /fapi/v1/openInterest

        Args:
            symbol: 交易对

        Returns:
            持仓量（合约张数）
        """
        if not symbol or not symbol.strip():
            raise ValueError("交易对不能为空")

        symbol = symbol.strip().upper()

        data = await self._request("GET", "/fapi/v1/openInterest", {"symbol": symbol}, signed=False)

        if not isinstance(data, dict):
            return 0.0

        return float(data.get("openInterest", 0))
