"""全策略订单执行边界回归，禁止接真实交易所。"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from shared import binance_api as api


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(api._ORDER_WRITE_ENDPOINTS))
@pytest.mark.parametrize("enabled", [False, True])
async def test_mislabelled_order_never_gets_read_retry(monkeypatch, path, enabled):
    client = api.BinanceClient('a', 'b')
    monkeypatch.setattr(api, 'is_api_retry_enabled', lambda: enabled)
    client._request_read = AsyncMock(side_effect=AssertionError('禁止进入读重试'))
    client._request_once = AsyncMock(side_effect=asyncio.TimeoutError())
    client._verify_write_by_client_id = AsyncMock(return_value=None)
    key = 'clientAlgoId' if path in api._ALGO_WRITE_ENDPOINTS else 'newClientOrderId'
    with pytest.raises(api.UnknownOrderResultError) as error:
        await client._request('POST', path, {'symbol':'ETHUSDT',key:'order-A'}, idempotent=True)
    assert error.value.client_order_id == 'order-A'
    client._request_once.assert_awaited_once()
    client._verify_write_by_client_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_conflicting_wire_and_recovery_ids_do_not_dispatch():
    client = api.BinanceClient('a', 'b')
    client._request_once = AsyncMock()
    with pytest.raises(api.PreSubmissionError):
        await client._request('POST','/fapi/v1/order',{'newClientOrderId':'a'},idempotency_key='b')
    client._request_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_order_executor_same_task_cancel_never_replays():
    from shared.order_submission_authorization import execute_once
    origin = asyncio.current_task()
    async def send():
        assert asyncio.current_task() is origin
        raise asyncio.CancelledError
    recover = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await execute_once(send, recover)
    recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_original_key_is_bound_to_wire_and_query():
    client = api.BinanceClient('a','b')
    client._request_once = AsyncMock(return_value={'orderId':1})
    source = {'symbol':'ETHUSDT'}
    await client._request('POST','/fapi/v1/order',source,idempotency_key='key')
    assert client._request_once.call_args.args[2]['newClientOrderId']=='key'
    assert 'newClientOrderId' not in source


@pytest.mark.asyncio
async def test_grid_malformed_ack_only_recovers_matching_order():
    from strategies.grid.execution.exchange import GridExchange
    client = api.BinanceClient('a','b',use_unified_account=True)
    client._request_once = AsyncMock(return_value={'orderId':1,'clientOrderId':'different'})
    exchange = GridExchange(client)
    exchange.query_order = AsyncMock(return_value={
        'symbol':'ETHUSDT', 'orderId':5, 'clientOrderId':'original'})
    result = await exchange.place_limit('BUY', 1, 2, 'original')
    assert result['orderId'] == 5
    client._request_once.assert_awaited_once()
    exchange.query_order.assert_awaited_once_with('original')


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
async def test_redirect_never_replays_submission(status):
    from aiohttp import web
    received = []
    async def handle(request):
        received.append(request.method)
        if request.path == '/second':
            return web.json_response({'orderId':1})
        return web.Response(status=status, headers={'Location':'/second'})
    app = web.Application()
    app.router.add_route('*','/{path:.*}', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner,'127.0.0.1',0)
    await site.start()
    client = api.BinanceClient('a','b', use_unified_account=False)
    client.base_url = 'http://127.0.0.1:'+str(runner.addresses[0][1])
    client._verify_write_by_client_id = AsyncMock(return_value=None)
    try:
        with pytest.raises(api.UnknownOrderResultError):
            await client._request('POST','/fapi/v1/order',{'symbol':'ETHUSDT','newClientOrderId':'one'})
        assert received == ['POST']
        client._verify_write_by_client_id.assert_awaited_once()
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_private_grid_path_cannot_write_with_read_only_client(monkeypatch):
    from shared.readonly_client import ReadOnlyBinanceClient, ReadOnlyViolationError
    from strategies.grid.execution.exchange import GridExchange
    transport = AsyncMock(return_value={'orderId':3})
    monkeypatch.setattr(api.BinanceClient, '_request_once',transport)
    exchange = GridExchange(ReadOnlyBinanceClient('a','b',use_unified_account=True))
    with pytest.raises(ReadOnlyViolationError):
        await exchange.place_limit('BUY',1,2,'shadow')
    transport.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_string_code_must_still_verify():
    client = api.BinanceClient('a','b')
    client._request_once = AsyncMock(side_effect=api.BinanceAPIError('-1007','timeout'))
    client._verify_write_by_client_id = AsyncMock(return_value=None)
    with pytest.raises(api.UnknownOrderResultError):
        await client._request('POST','/fapi/v1/order',{'symbol':'BTCUSDT','newClientOrderId':'abc'})
    client._verify_write_by_client_id.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['callback','guard'])
async def test_unsent_denial_is_never_recovered_from_old_order(stage):
    from shared.order_submission_authorization import bind_submission_authorization
    client = api.BinanceClient('a','b', use_unified_account=False)
    client._init_session = AsyncMock()
    async def authorize():
        if stage == 'callback':
            raise TimeoutError('authorization')
    def deny(*args):
        raise TimeoutError('guard')
    client._new_risk_submit_guard = deny
    client._verify_write_by_client_id = AsyncMock(return_value={
        'orderId':19,'symbol':'BTCUSDT','clientOrderId':'abc'})
    with bind_submission_authorization(authorize) as attempt:
        with pytest.raises(TimeoutError):
            await client._request('POST','/fapi/v1/order',{'symbol':'BTCUSDT','newClientOrderId':'abc'})
        assert attempt.denied_before_transport and not attempt.transport_started
        client._verify_write_by_client_id.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body', [(201,{'orderId':1}),(202,{'code':0}),(204,None),
                                        (200,{'orderId':2,'code':False}),(200,{'code':None})])
async def test_unexpected_success_status_or_ack_triggers_query(status,body):
    from unittest.mock import MagicMock
    client = api.BinanceClient('a','b',use_unified_account=False)
    client._init_session = AsyncMock()
    client.session = MagicMock()
    response = client.session.request.return_value.__aenter__.return_value
    response.status, response.headers = status, {}
    response.json = AsyncMock(return_value=body)
    client._verify_write_by_client_id = AsyncMock(return_value=None)
    with pytest.raises(api.UnknownOrderResultError):
        await client._request('POST','/fapi/v1/order',{'symbol':'BTCUSDT','newClientOrderId':'abc'})
    client._verify_write_by_client_id.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('code,reduce', [('-5022',False),('-2022',True)])
async def test_grid_string_rejection_is_definitive(code,reduce):
    from strategies.grid.execution.exchange import GridExchange, MakerOrderRejected, ReduceOnlyOrderRejected
    client = api.BinanceClient('a','b',use_unified_account=True)
    client._request_once = AsyncMock(side_effect=api.BinanceAPIError(code,'rejected'))
    client._request = AsyncMock()
    with pytest.raises(ReduceOnlyOrderRejected if reduce else MakerOrderRejected):
        await GridExchange(client).place_limit('SELL',1,2,'no',reduce_only=reduce)
    client._request.assert_not_called()
