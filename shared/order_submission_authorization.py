"""Task-local final order authorization using the existing held policy connection."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

_authorization = ContextVar('entry_submission_authorization', default=None)


@dataclass
class SubmissionAttempt:
    callback: object
    owner: object
    active: bool = True
    transport_started: bool = False
    denied_before_transport: bool = False
    include_params: bool = False


def is_new_risk_order(method, endpoint, params):
    return (method.upper() == 'POST'
            and endpoint in ('/fapi/v1/order', '/papi/v1/um/order')
            and str(params.get('reduceOnly', False)).lower() != 'true'
            and str(params.get('closePosition', False)).lower() != 'true')


@contextmanager
def bind_submission_authorization(callback, *, include_params=False):
    attempt = SubmissionAttempt(callback, asyncio.current_task(), include_params=include_params)
    token = _authorization.set(attempt)
    try:
        yield attempt
    finally:
        attempt.active = False
        _authorization.reset(token)


async def authorize_submission(method, endpoint, params):
    attempt = _authorization.get()
    if attempt is not None and is_new_risk_order(method, endpoint, params):
        if not attempt.active or attempt.owner is not asyncio.current_task():
            raise RuntimeError('submission_authorization_scope_invalid')
        try:
            if attempt.include_params:
                await attempt.callback(params)
            else:
                await attempt.callback()
        except Exception:
            if not attempt.transport_started:
                attempt.denied_before_transport = True
            raise


def reject_before_transport(method, endpoint, params):
    attempt = _authorization.get()
    if (attempt is not None and attempt.owner is asyncio.current_task()
            and is_new_risk_order(method, endpoint, params) and not attempt.transport_started):
        attempt.denied_before_transport = True


def mark_transport_started(method, endpoint, params):
    attempt = _authorization.get()
    if attempt is not None and is_new_risk_order(method, endpoint, params):
        attempt.transport_started = True


class AmbiguousAck(Exception):
    """回执不能证明请求已受理或被拒绝。"""


@dataclass(frozen=True)
class OrderIdentity:
    symbol: str
    client_id: str
    algo: bool

    def validate(self, result, *, recovered=False):
        key, client = ('algoId', 'clientAlgoId') if self.algo else ('orderId', 'clientOrderId')
        if (not isinstance(result, dict) or type(result.get('code', 0)) not in (int, str)
                or result.get('code', 0) not in (0, '0', 200, '200')):
            raise AmbiguousAck('下单回执结构异常')
        number = result.get(key)
        if (type(number) not in (int, str) or not str(number).isascii()
                or not str(number).isdecimal() or not str(number).strip('0')):
            raise AmbiguousAck(f'下单响应缺少有效 {key}')
        # 直接回执可省略原请求字段。核对原单必须返回独立的完整身份。
        if (result.get('symbol', None if recovered else self.symbol) != self.symbol
                or self.client_id and result.get(client, None if recovered else self.client_id) != self.client_id):
            raise AmbiguousAck('下单响应的交易对或客户端标识不匹配')
        return result


async def execute_once(send, recover, identity=None):
    """与任务级授权同栈运行，取消须直接传播。恢复端口不持有提交回调。"""
    try:
        result = await send()
        return identity.validate(result) if identity else result
    except Exception as failure:
        attempt = _authorization.get()
        if (attempt is not None and attempt.owner is asyncio.current_task()
                and attempt.denied_before_transport and not attempt.transport_started):
            # 授权阶段已否决，禁止拿同标识历史订单覆盖本次未发送事实。
            raise
        # 适配器识别确定拒绝、未发出、允许查询及未知结果四种情况。
        # 只有适配器已按原客户端标识核对后才允许返回。
        return await recover(failure)
